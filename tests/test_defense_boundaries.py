"""Context boundaries and observable failed attempts; no provider calls."""

import asyncio
from dataclasses import asdict
import json
import unittest
from unittest.mock import patch

from labestra.kt4.contracts import RunMetadata
from labestra.kt4.runner import run_one
from labestra.kt4.response_schema import PlanResponse, AnswerResponse
from labestra.llm import CompletionFailure, FixtureModel, input_bound
from labestra.runner import ROOT
from labestra.schemas import Limits
from test_workflow import CORPUS, FRAGMENT, PLAN, Tools, draft, make_case


class DefenseBoundaryTests(unittest.TestCase):
    def run_case(self, case=None, *, model=None, raw=None, cap=8000, structured='json_object', client=None):
        case = case or make_case()
        config = json.loads((ROOT / 'configs/kt4.fixture.json').read_text())
        config['limits'] = asdict(case.limits)
        config['model'] = {'structured_output': structured}
        config['workflow'].update(max_input_tokens_per_call=cap,
                                  max_output_tokens_per_call=1500,
                                  context_window_tokens=max(cap + 1500, 40000))
        model = model or FixtureModel([PLAN] if case.phase == 'J1' else [draft()])
        meta = RunMetadata('boundary', 'boundary-' + case.phase, case.case_id,
                           'system', 'dev', 1, 'fixture')
        result, row, payload = asyncio.run(run_one(case, config, meta, raw or Tools(),
                                                  {'corpus1': CORPUS}, model=model, client=client))
        observations = [json.loads(line) for line in payload['observations.jsonl'].splitlines()]
        return result, observations, model

    def bound(self, name, payload, structured='json_object'):
        messages = [{'role': 'system', 'text': (ROOT / 'prompts' / (name + '.txt')).read_text()},
                    {'role': 'user', 'text': json.dumps(payload, ensure_ascii=False)}]
        reserve = (128 + max(len(json.dumps(c.model_json_schema(), ensure_ascii=False).encode())
                            for c in (PlanResponse, AnswerResponse))) if structured == 'json_schema' else 0
        return input_bound(messages) + reserve

    def test_j1_exact_boundary_and_one_byte_over_with_native_schema(self):
        case = make_case('J1')
        payload = {'question': case.question, 'search_query': case.search_query, 'history': []}
        for structured in ('json_object', 'json_schema'):
            cap = self.bound('plan', payload, structured)
            with self.subTest(structured=structured):
                result, _, model = self.run_case(case, cap=cap, structured=structured)
                self.assertEqual(result.stop_reason, 'corpus_selected')
                self.assertEqual(len(model.calls), 1)
                result, observations, model = self.run_case(case, cap=cap - 1, structured=structured)
                self.assertEqual((result.status, result.stop_reason), ('failed', 'context_overflow'))
                self.assertFalse(model.calls)
                self.assertFalse(any(o['type'] == 'generation' for o in observations))

    def test_mandatory_j2_context_overflow_precedes_search_and_generation(self):
        case = make_case(question='Mandatory question ' * 200)
        base = {'question': case.question, 'search_query': case.search_query, 'history': [],
                'corpus_revision_id': 'corpus1', 'fragments': []}
        cap = self.bound('answer', base) - 1
        raw = Tools()
        result, _, model = self.run_case(case, raw=raw, cap=cap)
        self.assertEqual((result.status, result.stop_reason), ('failed', 'context_overflow'))
        self.assertFalse(raw.calls or model.calls)

    def test_history_can_be_removed_without_losing_mandatory_question(self):
        case = make_case('J1', history=[{'role': 'user', 'text': 'history' * 2000}])
        cap = self.bound('plan', {'question': case.question, 'search_query': case.search_query, 'history': []})
        result, _, model = self.run_case(case, cap=cap)
        self.assertEqual(result.stop_reason, 'corpus_selected')
        sent = json.loads(model.calls[0][1]['text'])
        self.assertEqual(sent, {'question': case.question, 'search_query': case.search_query, 'history': []})
        self.assertTrue(result.limitations)

    def test_whole_fragment_fits_exactly_or_is_excluded_without_slicing(self):
        case = make_case()
        fragment = {k: getattr(FRAGMENT, k) for k in ('fragment_id', 'source_id', 'location', 'snapshot_sha256', 'text')}
        payload = {'question': case.question, 'search_query': case.search_query, 'history': [],
                   'corpus_revision_id': 'corpus1', 'fragments': [fragment]}
        cap = self.bound('answer', payload) + 128
        result, _, model = self.run_case(cap=cap)
        self.assertEqual(result.stop_reason, 'draft_ready')
        self.assertEqual(json.loads(model.calls[0][1]['text'])['fragments'][0]['text'], FRAGMENT.text)
        result, observations, model = self.run_case(cap=cap - 1)
        self.assertEqual(result.stop_reason, 'insufficient_evidence')
        self.assertFalse(model.calls)
        selected = next(o for o in observations if o['name'] == 'context_selected')
        self.assertEqual(selected['output'], {'included': [], 'excluded': ['f1']})

    def test_trace_has_failed_attempt_successful_attempt_and_paid_usage(self):
        model = FixtureModel([CompletionFailure('http_503', True, usage_known_zero=True), draft()])
        async def no_wait(_):
            pass
        with patch('labestra.kt4.runtime.asyncio.sleep', side_effect=no_wait):
            result, observations, _ = self.run_case(model=model)
        attempts = [o for o in observations if o['type'] == 'generation']
        self.assertEqual(len(attempts), 2)
        self.assertEqual((attempts[0]['level'], attempts[0]['status_message']), ('ERROR', 'http_503'))
        self.assertGreater(attempts[1]['usage_details']['input'], 0)
        self.assertEqual(result.usage.llm_calls, 2)
        self.assertTrue(all(o['parent_id'] is not None for o in attempts))

    def test_retry_exhausts_global_call_budget_before_second_api_attempt(self):
        model = FixtureModel([CompletionFailure('http_503', True, usage_known_zero=True), draft()])
        async def no_wait(_):
            pass
        with patch('labestra.kt4.runtime.asyncio.sleep', side_effect=no_wait):
            result, observations, _ = self.run_case(make_case(limits=Limits(max_llm_calls=1)), model=model)
        self.assertEqual((result.status, result.stop_reason), ('budget_exceeded', 'max_llm_calls'))
        self.assertEqual(len(model.calls), 1)
        self.assertEqual(sum(o['type'] == 'generation' for o in observations), 1)
        rejection = next(o for o in observations if o['name'] == 'reservation_rejected')
        self.assertEqual(rejection['output']['reason'], 'max_llm_calls')
        root = next(o for o in observations if o['parent_id'] is None)
        self.assertEqual(root['output']['result']['stop_reason'], 'max_llm_calls')

    def test_native_langfuse_export_contains_error_and_budget_stop(self):
        import socket
        from langfuse import Langfuse
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
        exporter = InMemorySpanExporter()
        client = Langfuse(public_key='pk-defense-native-test', secret_key='sk-defense-native-test',
                          base_url='http://localhost:3000', tracer_provider=TracerProvider(),
                          span_exporter=exporter)
        model = FixtureModel([CompletionFailure('http_503', True, usage_known_zero=True), draft()])
        async def no_wait(_):
            pass
        try:
            with patch.object(socket.socket, 'connect', side_effect=AssertionError('network forbidden')), \
                    patch('labestra.kt4.runtime.asyncio.sleep', side_effect=no_wait):
                self.run_case(make_case(limits=Limits(max_llm_calls=1)), model=model, client=client)
                client.flush()
            spans = exporter.get_finished_spans()
            attempts = [s for s in spans if s.attributes.get('langfuse.observation.type') == 'generation']
            self.assertEqual(len(attempts), 1)
            self.assertEqual(attempts[0].attributes['langfuse.observation.level'], 'ERROR')
            self.assertEqual(attempts[0].attributes['langfuse.observation.status_message'], 'http_503')
            rejected = next(s for s in spans if s.name == 'reservation_rejected')
            self.assertEqual(json.loads(rejected.attributes['langfuse.observation.output'])['reason'], 'max_llm_calls')
            root = next(s for s in spans if s.name == 'request')
            self.assertEqual(root.attributes['langfuse.observation.level'], 'WARNING')
            self.assertEqual(root.attributes['langfuse.observation.status_message'], 'max_llm_calls')
            self.assertEqual(json.loads(root.attributes['langfuse.observation.output'])['result']['status'], 'budget_exceeded')
            self.assertEqual(attempts[0].parent.span_id, root.context.span_id)
        finally:
            client.shutdown()

    def test_cost_reservation_rejected_without_model_call(self):
        # Fixture mode is free; test the shared reservation against a live tariff
        # without constructing any network client.
        from labestra.kt4.runtime import ExecutionRuntime
        from labestra.kt4.telemetry import Telemetry
        from labestra.kt4.replay import Recording
        from labestra.workflow_runtime import StopRun
        meta = RunMetadata('budget', 'budget', 'dev', 'system', 'dev', 1, 'fixture')
        telemetry = Telemetry(meta)
        rt = ExecutionRuntime('budget', Limits(max_cost=.001), mode='live',
                              pricing={'currency': 'USD', 'input_per_1000': 1.,
                                       'output_per_1000': 1., 'verified_on': '2026-12-20'},
                              telemetry=telemetry, recording=Recording())
        with telemetry.span('request', {}), self.assertRaises(StopRun) as stopped:
            rt._reserve('llm', 1, 100, 100)
        self.assertEqual(stopped.exception.reason, 'max_cost')
        self.assertEqual(rt.llm_calls, 0)
        self.assertEqual(telemetry.observations[-1]['output']['reason'], 'max_cost')


if __name__ == '__main__':
    unittest.main()
