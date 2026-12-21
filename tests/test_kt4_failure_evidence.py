import json
from pathlib import Path
import tempfile
import unittest

from labestra.kt4.failures import collect
from labestra.runner import digest


class FailureEvidenceTests(unittest.TestCase):
    def cohort(self, root, *, evidence=True):
        rows = []
        for i in range(3):
            d = root / str(i)
            d.mkdir()
            (d / 'result.json').write_text(json.dumps({'run_id': str(i)}))
            obs = [{'id': f'obs-{i}', 'name': 'extractive_answer', 'type': 'span',
                    'input': {'question': 'clinical survival'},
                    'output': {'answer': 'retrieval metric', 'stop_reason': 'draft_ready'}}] if evidence else []
            (d / 'observations.jsonl').write_text(''.join(json.dumps(o) + '\n' for o in obs))
            manifest = {'mode': 'live', 'trace_id': f'trace-{i}',
                        'artifact_sha256': {'observations.jsonl': digest(d / 'observations.jsonl')}}
            (d / 'manifest.json').write_text(json.dumps(manifest))
            rows.append({'run_id': str(i), 'case_id': str(i), 'split': 'visible',
                         'trace_id': f'trace-{i}', 'reason': 'wrong_action'})
        return {'candidates': rows}

    def test_baseline_decision_is_evidence_without_generation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            analyses = collect(self.cohort(root), root)
            self.assertEqual(len(analyses), 3)
            self.assertEqual(analyses[0]['step'], 'extractive_answer')
            self.assertEqual(analyses[0]['observed_output']['answer'], 'retrieval metric')

    def test_no_observations_cannot_support_a_cause(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaisesRegex(ValueError, 'Trace lacks evidence'):
                collect(self.cohort(root, evidence=False), root)

    def test_modified_trace_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            report = self.cohort(root)
            (root / '0' / 'observations.jsonl').write_text('{}\n')
            with self.assertRaisesRegex(ValueError, 'Trace evidence changed'):
                collect(report, root)


class BulkReadbackTests(unittest.TestCase):
    def test_paginated_cohort_keeps_only_wanted_traces_and_detects_local_tampering(self):
        from types import SimpleNamespace
        from labestra.kt4.fetch import bulk_client, fetch_trace
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / 'telemetry.json'
            path.write_text(json.dumps({'mode': 'live', 'trace_id': 'wanted'}))
            local = root / 'observations.jsonl'
            local.write_text(json.dumps({'started_at_utc': '2026-12-15T14:01:00+00:00'}) + '\n')
            (root / 'manifest.json').write_text(json.dumps({'artifact_sha256': {'observations.jsonl': digest(local)}}))
            calls = []
            def pages(**kwargs):
                calls.append(kwargs)
                index = 1 if kwargs.get('cursor') else 0
                rows = [{'traceId': 'other', 'id': 'outside', 'parentObservationId': None},
                        {'traceId': 'wanted', 'id': 'root', 'parentObservationId': None}]
                item = SimpleNamespace(model_dump=lambda **kw: rows[index])
                return SimpleNamespace(data=[item], meta=SimpleNamespace(cursor='next' if index == 0 else None))
            client = SimpleNamespace(api=SimpleNamespace(observations=SimpleNamespace(get_many=pages)))
            grouped = bulk_client(client, [path])
            self.assertEqual(fetch_trace(grouped, 'wanted')[0]['id'], 'root')
            self.assertEqual(len(calls), 2)
            self.assertIn('from_start_time', calls[0])
            local.write_text('{}\n')
            with self.assertRaisesRegex(ValueError, 'Local observations changed'):
                bulk_client(client, [path])
            self.assertEqual(len(calls), 2)
