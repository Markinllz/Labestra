"""Integration checks: offline SDK scopes, budgets, recordings, freeze and replay."""

import asyncio
from dataclasses import asdict, replace
from datetime import datetime
import hashlib
import json
from pathlib import Path
import socket
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from labestra.kt4.contracts import ModelReply, RunMetadata
from labestra.kt4.experiment import code_hashes, validate_frozen
from labestra.kt4.replay import Recording, ReplaySession, clean
from labestra.kt4.runner import run_one, replay_run
from labestra.kt4.runtime import ExecutionRuntime
from labestra.kt4.telemetry import Telemetry
from labestra.llm import CompletionFailure, FixtureModel
from labestra.runner import ROOT, digest, publish
from labestra.schemas import Limits, ToolError, ToolFailure
from labestra.workflow_runtime import StopRun
from test_workflow import Tools, CORPUS, draft, make_case, PLAN


def frozen_config(directory):
    value = json.loads((ROOT / 'configs/kt4.experiment.example.json').read_text())
    live = json.loads((ROOT / 'configs/workflow.live.example.json').read_text())
    live['model'].update(model_id='test-model', base_url='https://example.invalid/v1')
    live['pricing'].update(currency='USD', input_per_1000=1., output_per_1000=1.,
                           verified_on='2026-12-15', source='synthetic unit test only')
    live['limits'].update(currency='USD', max_cost=1.)
    live['session_max_cost'] = 1.
    live['workflow']['token_bound_verified'] = True
    model = Path(directory) / 'live.json'
    model.write_text(json.dumps(live))
    value.update(status='frozen', frozen_at_utc='2026-12-15T12:00:00Z',
        code_commit=subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip(),
        file_sha256=code_hashes(ROOT), model_config=str(model), model_config_sha256=digest(model),
        model_config_content=model.read_bytes().decode('utf-8'),
        public_manifest_sha256=digest(ROOT / 'data/manifest.json'),
        reviewed_gold_sha256={s: digest(ROOT / f'eval/review/gold.{s}.jsonl') for s in ('dev', 'visible')})
    value['evaluation'].update(rubric_sha256=digest(ROOT / 'labestra/kt4/rubric.txt'), j1_selection_policy='top3')
    value['observability']['prompt_versions'] = {n: {'name': 'labestra-' + n, 'version': 1,
        'sha256': digest(ROOT / 'prompts' / (n + '.txt'))} for n in ('plan', 'answer')}
    return value


class IntegrationTests(unittest.TestCase):
    def run_case(self, phase='J2', variant='system', model=None, raw=None, **kw):
        case = kw.pop('case', make_case(phase))
        config = json.loads((ROOT / 'configs/kt4.fixture.json').read_text())
        config['limits'] = asdict(case.limits)
        meta = RunMetadata('test', 'test-' + phase, case.case_id, variant, 'dev', 1, 'fixture')
        model = model or FixtureModel([PLAN] if phase == 'J1' else [draft()])
        return asyncio.run(run_one(case, config, meta, raw or Tools(), {'corpus1': CORPUS}, model=model, **kw)), config, meta

    def test_j1_j2_baseline_and_system_record_and_replay_without_network(self):
        for phase in ('J1', 'J2'):
            for variant in ('baseline', 'system'):
                with self.subTest(phase=phase, variant=variant), tempfile.TemporaryDirectory() as name:
                    (result, row, payload), config, meta = self.run_case(phase, variant)
                    self.assertEqual(result.status, 'completed')
                    self.assertEqual(row['mode'], 'fixture')
                    observations = [json.loads(l) for l in payload['observations.jsonl'].splitlines()]
                    self.assertEqual(sum(r['parent_id'] is None for r in observations), 1)
                    self.assertTrue(all(o['trace_id'] == row['trace_id'] for o in observations))
                    self.assertEqual(sum(o['type'] == 'generation' for o in observations), variant == 'system')
                    directory = Path(name) / 'run'
                    manifest = {**asdict(meta), 'prompt_texts': {n: (ROOT / 'prompts' / (n + '.txt')).read_text()
                        for n in ('plan', 'answer')}, 'experiment_id': 'dev',
                        'artifact_sha256': {n: hashlib.sha256(v.encode()).hexdigest() for n, v in payload.items()}}
                    payload['manifest.json'] = json.dumps(manifest)
                    publish(directory, payload)
                    with patch.object(socket.socket, 'connect', side_effect=AssertionError('network forbidden')):
                        replayed = replay_run(directory, Path(name) / 'replay')
                    self.assertEqual(replayed.answer, result.answer)
                    self.assertEqual(replayed.claims, result.claims)
                    self.assertEqual(replayed.mode, 'replay')
                    (directory / 'recording.json').write_text('{}')
                    with self.assertRaisesRegex(ValueError, 'changed'):
                        replay_run(directory, Path(name) / 'tampered')

    def test_tool_error_and_budget_are_recorded(self):
        failure = ToolFailure(ToolError('not_found', 'not_found', False))
        (result, row, payload), _, _ = self.run_case(raw=Tools(errors=[failure]))
        self.assertEqual(result.stop_reason, 'not_found')
        self.assertEqual(row['tool_errors'], 1)
        calls = json.loads(payload['recording.json'])['calls']
        self.assertTrue(any(c['kind'] == 'tool' and c['error'] for c in calls))
        (result, row, _), _, _ = self.run_case(case=make_case(limits=Limits(max_steps=1)))
        self.assertEqual((result.status, result.stop_reason), ('budget_exceeded', 'max_steps'))
        self.assertEqual(result.usage.llm_calls, 0)

    def test_unknown_usage_stops_without_another_generation(self):
        model = FixtureModel([ModelReply(json.dumps(draft()), None, 2, 'test'), draft()])
        (result, row, _), _, _ = self.run_case(model=model)
        self.assertEqual(result.stop_reason, 'usage_unknown')
        self.assertIsNone(result.usage.cost)
        self.assertFalse(row['usage_complete'])
        self.assertEqual(len(model.calls), 1)

    def test_retries_require_explicit_zero_charge_and_count_each_attempt(self):
        model = FixtureModel([CompletionFailure('http_503', True, usage_known_zero=True), draft()])
        async def no_wait(_):
            return None
        with patch('labestra.kt4.runtime.asyncio.sleep', side_effect=no_wait):
            (result, row, payload), _, _ = self.run_case(model=model)
        self.assertEqual(result.status, 'completed')
        self.assertEqual(result.usage.llm_calls, 2)
        self.assertEqual(len(model.calls), 2)
        self.assertTrue(row['usage_complete'])
        calls = json.loads(payload['recording.json'])['calls']
        self.assertTrue(any(c['name'] == 'retry_backoff' for c in calls))
        paid = FixtureModel([CompletionFailure('incomplete_completion', True,
                             completion=ModelReply('partial', 10, 4, 'test')), draft()])
        (result, row, _), _, _ = self.run_case(model=paid)
        self.assertEqual(result.stop_reason, 'incomplete_completion')
        self.assertEqual(result.usage.input_tokens, 10)
        self.assertEqual(len(paid.calls), 1)

    def test_usage_is_counted_before_invalid_schema(self):
        model = FixtureModel([ModelReply('{}', 10, 5, 'test'), ModelReply('{}', 10, 5, 'test')])
        (result, row, _), _, _ = self.run_case(model=model)
        self.assertEqual(result.stop_reason, 'invalid_model_output')
        self.assertEqual(result.usage.input_tokens, 20)
        self.assertEqual(result.usage.output_tokens, 10)
        self.assertEqual(result.usage.llm_calls, 2)

    def test_async_cancellation_closes_task_and_marks_usage_unknown(self):
        class Model:
            mode, model_id = 'fixture', 'async-test'
            closed = False
            async def complete(self, *args, **kwargs):
                try:
                    await asyncio.sleep(10)
                finally:
                    self.closed = True
        async def run():
            flag = [False]
            model = Model()
            meta = RunMetadata('t', 't', 'c', 'system', 'dev', 1, 'fixture')
            rt = ExecutionRuntime('t', Limits(), telemetry=Telemetry(meta), recording=Recording(),
                                  cancelled=lambda: flag[0])
            async def cancel():
                await asyncio.sleep(.01)
                flag[0] = True
            task = asyncio.create_task(cancel())
            with self.assertRaises(StopRun):
                await rt.allm(model, [{'role': 'user', 'text': 'test'}], max_tokens=10, temperature=0, timeout=1)
            await task
            self.assertTrue(model.closed)
            self.assertFalse(rt.measurement_complete)
        asyncio.run(run())

    def test_replay_is_ordered_and_does_not_ignore_unused_calls(self):
        with tempfile.TemporaryDirectory() as name:
            recorder = Recording()
            recorder.add('tool', 'search', {'q': 'a'}, [])
            path = Path(name) / 'calls.json'
            path.write_text(json.dumps(recorder.payload()))
            replay = ReplaySession(path)
            with self.assertRaises(ValueError):
                replay.consume(kind='tool', name='search', request={'q': 'b'})
            with self.assertRaises(ValueError):
                replay.assert_exhausted()
            replay.consume(kind='tool', name='search', request={'q': 'a'})
            replay.assert_exhausted()
            with self.assertRaises(ValueError):
                replay.consume(kind='tool', name='search', request={'q': 'a'})

    def test_secrets_are_redacted_and_live_trace_cannot_be_faked(self):
        with patch.dict('os.environ', {'LABESTRA_API_KEY': 'unit-secret-only'}):
            self.assertNotIn('unit-secret-only', json.dumps(clean({'text': 'unit-secret-only', 'api_key': 'x'})))
        meta = RunMetadata('s', 'r', 'c', 'system', 'dev', 1, 'live')
        with self.assertRaisesRegex(ValueError, 'Langfuse'):
            Telemetry(meta)

    def test_real_langfuse_sdk_emits_hierarchy_without_network(self):
        from langfuse import Langfuse
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
        exporter = InMemorySpanExporter()
        client = Langfuse(public_key='pk-integration-test', secret_key='sk-integration-test',
                          base_url='http://localhost:3000', tracer_provider=TracerProvider(), span_exporter=exporter)
        try:
            meta = RunMetadata('s', 'native-sdk-test', 'c', 'system', 'dev', 1, 'live')
            t = Telemetry(meta, client=client)
            with patch.object(socket.socket, 'connect', side_effect=AssertionError('network forbidden')):
                with t.span('request', {'question': 'test'}):
                    with t.span('llm', {'messages': []}, kind='generation', model='test') as obs:
                        obs.update(output='answer', usage_details={'input': 2, 'output': 1},
                                   cost_details={'input': .01, 'output': .02})
                client.flush()
            spans = exporter.get_finished_spans()
            self.assertEqual(len(spans), 2)
            child = next(s for s in spans if s.name == 'llm')
            parent = next(s for s in spans if s.name == 'request')
            self.assertEqual(child.parent.span_id, parent.context.span_id)
            self.assertEqual(f'{parent.context.trace_id:032x}', t.trace_id)
        finally:
            client.shutdown()


class FreezeTests(unittest.TestCase):
    def test_incomplete_or_changed_experiment_is_rejected(self):
        with tempfile.TemporaryDirectory() as name:
            config = frozen_config(Path(name))
            validate_frozen(ROOT, config)
            for field in ('code_commit', 'model_config_sha256', 'file_sha256'):
                changed = dict(config, **{field: None})
                with self.subTest(field=field), self.assertRaises(ValueError):
                    validate_frozen(ROOT, changed)
            config['evaluation']['j1_selection_policy'] = None
            with self.assertRaises(ValueError):
                validate_frozen(ROOT, config)

    def test_offline_analysis_uses_archived_config_without_local_credentials_file(self):
        with tempfile.TemporaryDirectory() as name:
            config = frozen_config(Path(name))
            Path(config['model_config']).unlink()
            validate_frozen(ROOT, config, require_current_code=False)
            with self.assertRaises((ValueError, OSError)):
                validate_frozen(ROOT, config)
            config['model_config_content'] += ' '
            with self.assertRaisesRegex(ValueError, 'archived'):
                validate_frozen(ROOT, config, require_current_code=False)

    def test_private_gate_reads_counts_from_sealed_gold(self):
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name)
            config = frozen_config(directory)
            private = directory / 'private'
            private.mkdir()
            (private / 'manifest.json').write_text('{}')
            config['private_manifest_sha256'] = digest(private / 'manifest.json')
            stats = {'private': {'sealed_gold': {'holdout': {'cases': 12, 'reviewed': 12}},
                                 'holdout_corpora': 6}}
            with patch('labestra.kt4.experiment.audit', return_value=stats):
                validate_frozen(ROOT, config, private=private)
                stats['private']['sealed_gold']['holdout']['reviewed'] = 11
                with self.assertRaisesRegex(ValueError, 'reviewed gold'):
                    validate_frozen(ROOT, config, private=private)

    def test_changed_prompt_or_code_is_rejected(self):
        with tempfile.TemporaryDirectory() as name:
            config = frozen_config(Path(name))
            config['observability']['prompt_versions']['answer']['version'] = 'latest'
            with self.assertRaises(ValueError):
                validate_frozen(ROOT, config)
            config = frozen_config(Path(name))
            config['file_sha256']['labestra/workflow.py'] = '0' * 64
            with self.assertRaises(ValueError):
                validate_frozen(ROOT, config)


class ReadbackTests(unittest.TestCase):
    def test_paginated_native_observations_and_root_output_are_checked(self):
        from types import SimpleNamespace
        from labestra.kt4.fetch import readback
        class Observation:
            def __init__(self, value):
                self.value = value
            def model_dump(self, **kwargs):
                return self.value
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            directory = root / 'sessions' / 'case'
            directory.mkdir(parents=True)
            row = {'run_id': 'r', 'trace_id': 'a' * 32, 'mode': 'live'}
            result = {'usage': {'llm_calls': 1}}
            (directory / 'telemetry.json').write_text(json.dumps(row))
            (directory / 'result.json').write_text(json.dumps(result))
            (directory / 'manifest.json').write_text(json.dumps({'artifact_sha256': {
                'telemetry.json': digest(directory / 'telemetry.json')}}))
            observations = [
                {'trace_id': row['trace_id'], 'id': 'root', 'parent_observation_id': None,
                 'name': 'request', 'type': 'SPAN', 'output': json.dumps({'telemetry': row, 'result': result})},
                {'trace_id': row['trace_id'], 'id': 'child', 'parent_observation_id': 'root',
                 'name': 'llm', 'type': 'GENERATION', 'output': 'test'}]
            calls = []
            camel = [False]
            def pages(**kwargs):
                calls.append(kwargs)
                index = 1 if kwargs.get('cursor') else 0
                item = dict(observations[index])
                if camel[0]:
                    item['traceId'] = item.pop('trace_id')
                    item['parentObservationId'] = item.pop('parent_observation_id')
                return SimpleNamespace(data=[Observation(item)],
                                       meta=SimpleNamespace(cursor='next' if index == 0 else None))
            client = SimpleNamespace(api=SimpleNamespace(observations=SimpleNamespace(get_many=pages)))
            records = readback(client, root / 'sessions', root / 'readback')
            self.assertEqual(records, [row])
            self.assertEqual(len(calls), 2)
            camel[0] = True
            self.assertEqual(readback(client, root / 'sessions', root / 'readback-camel'), [row])
            observations[0].update(parent_observation_id='sdk-virtual-parent', is_root_observation=True)
            self.assertEqual(readback(client, root / 'sessions', root / 'readback-logical-root'), [row])
            observations[0]['output'] = json.dumps({'telemetry': {**row, 'mode': 'fixture'}, 'result': result})
            with self.assertRaisesRegex(ValueError, 'differs'):
                readback(client, root / 'sessions', root / 'bad')

    def test_prompt_versions_are_numeric_and_hash_checked(self):
        from types import SimpleNamespace
        from labestra.kt4.prompts import load
        specs = {n: {'name': n, 'version': 1, 'sha256': digest(ROOT / 'prompts' / (n + '.txt'))}
                 for n in ('plan', 'answer')}
        calls = []
        def get(name, **kwargs):
            calls.append(kwargs)
            return SimpleNamespace(version=1, prompt=(ROOT / 'prompts' / (name + '.txt')).read_text())
        client = SimpleNamespace(get_prompt=get)
        texts, objects = load(client, ROOT, specs)
        self.assertEqual(set(texts), {'plan', 'answer'})
        self.assertTrue(all(c['version'] == 1 and c['max_retries'] == 0 for c in calls))
        specs['answer']['sha256'] = '0' * 64
        with self.assertRaisesRegex(ValueError, 'differs'):
            load(client, ROOT, specs)


class TokenPreflightTests(unittest.TestCase):
    def test_fixture_usage_is_never_presented_as_provider_measurement(self):
        from labestra.kt4.token_audit import audit
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            (root / 'manifest.json').write_text('{"mode":"fixture"}')
            (root / 'config.json').write_text('{"workflow":{"max_input_tokens_per_call":1000}}')
            recorder = Recording()
            recorder.add('model', 'plan', {'model_id': 'fixture/scripted-v1',
                'messages': [{'role': 'user', 'text': 'test'}], 'response_format': 'json_object'},
                {'input_tokens': 999, 'model_version': 'fixture'})
            (root / 'recording.json').write_text(json.dumps(recorder.payload()))
            report = audit(root, 'openai/gpt-4.1-mini', lambda m: 5, 'test-counter', preflight=True)
            self.assertEqual(report['mode'], 'preflight')
            self.assertIsNone(report['records'][0]['actual_input_tokens'])
            self.assertIsNone(report['records'][0]['model_version'])
            with self.assertRaises(ValueError):
                audit(root, 'openai/gpt-4.1-mini', lambda m: 5, 'test-counter')
