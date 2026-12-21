"""Public archives and synthetic inputs only. No Langfuse credentials or private data."""

from copy import deepcopy
from dataclasses import asdict
import json
from pathlib import Path
import tempfile
import unittest

from dataset_tools.validation import read_json
from labestra.kt4.artifacts import RUBRIC, kt3_comparison, observations, quality, references, sessions
from labestra.runner import ROOT, digest
from labestra.kt4.dashboard import build, comparison_page, dashboard_page
from labestra.kt4.langfuse_dashboard import dashboard as native_dashboard
from labestra.kt4.metrics import live_metrics, retrieval_metrics
from labestra.kt4.review import assess, packet, write_forms


def observation(**changes):
    defaults = dict(trace_id='t1', run_id='r1', case_id='visible-01', variant='system',
                    split='visible', repeat_index=1, mode='live', status='completed',
                    stop_reason='corpus_selected', e2e_seconds=10, human_wait_seconds=6,
                    ttft_seconds=0.25, steps=4, tool_attempts=3, tool_errors=1,
                    input_tokens=25, output_tokens=5, cost=0.03, currency='USD',
                    usage_complete=True, escalated=False)
    return {**defaults, **changes}


def jsonl(path, rows):
    path.write_text(''.join(json.dumps(r) + '\n' for r in rows), encoding='utf-8')
    return path


class RetrievalTests(unittest.TestCase):
    def test_population_includes_empty_and_missing_rankings(self):
        qrels = {'a': {'x': 1}, 'b': {'y': 2}, 'c': {'z': 1}, 'd': {}, 'e': {'z': 0}}
        report = retrieval_metrics(qrels, {'a': {'x': 1, 'f': 0}, 'b': {}, 'extra': {'q': 1}})
        self.assertEqual((report['queries'], report['empty_rankings'], report['empty_gold']), (3, 2, 2))
        self.assertAlmostEqual(report['recall_at_20'], 1 / 3)
        self.assertAlmostEqual(report['precision_at_k'], 1 / 6)
        self.assertAlmostEqual(report['precision_at_20'], 1 / 60)
        self.assertEqual(retrieval_metrics({'a': {'x': 1}}, {})['recall_at_20'], 0)
        self.assertIsNone(retrieval_metrics({}, {})['precision_at_k'])

    def test_ties_resolved_before_truncation(self):
        docs = {f's{i:02d}': 1.0 for i in reversed(range(21))}
        scores = retrieval_metrics({'q': {'s00': 1, 's19': 1, 's20': 1}}, {'q': docs})
        self.assertEqual(scores['precision_at_k'], .1)
        self.assertAlmostEqual(scores['recall_at_20'], 2 / 3)
        with self.assertRaises(ValueError):
            retrieval_metrics({'q': {'a': 1}}, {'q': {'a': float('nan')}})


class LiveTests(unittest.TestCase):
    def test_langfuse_filters_on_every_widget(self):
        template = native_dashboard('kt4-v1')
        self.assertTrue(template['$langfuseDashboard'])
        self.assertEqual(len(template['widgets']), 16)
        for w in template['widgets']:
            self.assertLessEqual(w['x'] + w['x_size'], 12)
            widget = w['widget']
            self.assertIn('mode:live', widget['filters'][0]['value'])
            if 'TTFT' in widget['name']:
                self.assertEqual(widget['filters'][1]['value'], ['GENERATION'])
                self.assertIn('system', widget['name'])
        ids = {('visible', 'system'): {'s2', 's1'}}
        widgets = native_dashboard('kt4-v1', sessions=ids)['widgets']
        self.assertEqual(len(widgets), 5)
        self.assertEqual(widgets[0]['widget']['filters'][0]['value'], ['s1', 's2'])
        ids['visible', 'baseline'] = {'s1'}
        with self.assertRaises(ValueError):
            native_dashboard('kt4-v1', sessions=ids)

    def test_measurement_units_and_statuses(self):
        report = live_metrics([
            observation(ttft_seconds=[.1, None, .3], stop_reason='outside_scope', escalated=True),
            observation(ttft_seconds=1., status='needs_clarification', tool_attempts=1, tool_errors=0),
            observation(status='failed', stop_reason='empty_search', ttft_seconds=None,
                        human_wait_seconds=None, e2e_seconds=40, steps=1)])
        self.assertEqual(report['ttft_seconds'], {'n': 3, 'median': .3, 'p95': 1.})
        self.assertEqual(report['missing_ttft'], 2)
        self.assertEqual(report['nonhuman_seconds'], {'n': 2, 'median': 4, 'p95': 4})
        self.assertEqual(report['e2e_seconds']['p95'], 40)
        self.assertEqual(report['steps']['mean'], 3)
        self.assertEqual(report['steps']['p95'], 4)
        for k in ('completed', 'refusal', 'clarification', 'escalation'):
            self.assertEqual(report[k], {'numerator': 1, 'denominator': 3, 'value': 1 / 3})
        self.assertEqual(report['tool_error']['value'], 2 / 7)

    def test_costs_partial_usage_and_baseline(self):
        data = live_metrics([
            observation(cost=.1), observation(cost=.2), observation(cost=2, currency='EUR'),
            observation(usage_complete=False, cost=0, input_tokens=None, output_tokens=None),
            observation(cost=None, currency=None)])
        self.assertEqual(data['cost_unknown'], 2)
        self.assertEqual(data['usage_unknown'], 1)
        self.assertEqual(data['input_tokens'], 100)
        self.assertEqual(data['costs']['USD'], {'n': 2, 'subtotal': .3, 'per_task': .15})
        self.assertEqual(data['costs']['EUR']['subtotal'], 2)
        empty = live_metrics([observation(usage_complete=False, cost=None, tool_attempts=0, tool_errors=0)])
        self.assertIsNone(empty['input_tokens'])
        self.assertIsNone(empty['tool_error']['value'])
        self.assertEqual(empty['costs'], {})
        baseline = live_metrics([observation(variant='baseline', ttft_seconds=None, cost=0)])
        self.assertEqual(baseline['ttft_seconds']['n'], 0)
        self.assertIsNone(baseline['ttft_seconds']['median'])
        self.assertEqual(baseline['cost_unknown'], 0)

    def test_reject_invalid_telemetry(self):
        for changes in (dict(mode='fixture'), dict(human_wait_seconds=11), dict(steps=True),
                        dict(tool_errors=4), dict(variant='baseline'), dict(ttft_seconds=-1),
                        dict(usage_complete='false'), dict(cost=float('inf')), dict(currency='')):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                live_metrics([observation(**changes)])

    def test_repeats_splits_extra_attempts_and_links(self):
        rows = [observation(tool_errors=0),
                observation(run_id='r2', trace_id='t2', repeat_index=2, e2e_seconds=20),
                observation(run_id='retry', trace_id='t3', status='failed', stop_reason='<b>'),
                observation(run_id='r4', trace_id='t4', split='holdout', case_id='h', e2e_seconds=310),
                observation(run_id='r5', trace_id='t5', variant='baseline', case_id='v2', ttft_seconds=None)]
        counts = {'by_split': {k: {'expected': 6, 'recorded': 1} for k in ('visible', 'holdout')},
                  'expected': 12, 'unique_slots': 4, 'missing': 8, 'extra_attempts': 1, 'usage_unknown': 0}
        report = build(rows, counts, {'r5': {'accepted': 0}}, project_url='https://example.org/project/a/')
        visible = report['groups']['visible']['system']
        self.assertEqual(visible['all']['runs'], 3)
        self.assertEqual(visible['spread']['e2e_seconds.median'], {'n': 2, 'min': 10, 'max': 20})
        self.assertEqual(visible['repeats'][2]['runs'], 0)
        self.assertEqual(report['groups']['holdout']['system']['all']['e2e_seconds']['median'], 310)
        self.assertEqual(len(report['candidates']), 3)
        self.assertEqual(report['candidates'][0]['url'], 'https://example.org/project/a/traces/t3')
        page = dashboard_page(report)
        self.assertIn('&lt;b&gt;', page)
        self.assertIn('https://example.org/project/a/traces/t3', page)
        self.assertIn('0,00% <small>0/1', page)
        with self.assertRaises(ValueError):
            build(rows, counts, {}, project_url='javascript:alert(1)')


class ArchiveTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.refs = references()
        cls.report, cls.records = kt3_comparison(cls.refs)

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name)

    def test_public_parity_by_query_and_macro(self):
        for data in self.report.values():
            self.assertEqual(data['n'], 10)
            self.assertAlmostEqual(data['precision_at_20'], .055)
            for key in ('recall_at_20', 'precision_at_k'):
                self.assertAlmostEqual(data[key]['delta'], 0.)
                self.assertEqual(data[key]['different_queries'], [])
        self.assertIn('7,78%', comparison_page(self.report))
        self.assertIn('5,50%', comparison_page(self.report))

    def test_export_filters_and_session_join(self):
        sample = self.records[0]
        result = sample['result']
        row = observation(variant=result['variant'], ttft_seconds=None, run_id=sample['run_id'])
        export = jsonl(self.base / 'export.jsonl', [row, observation(mode='replay'),
                       observation(mode='fixture'), observation(split='dev')])
        live, counts = observations(export, self.refs)
        self.assertEqual(live, [row])
        self.assertEqual(counts['excluded'], {'dev': 1, 'fixture': 1, 'replay': 1})
        self.assertEqual(counts['missing'], 143)
        self.assertEqual(build(live, counts, {})['groups']['visible']['baseline']['all']['runs'], 1)
        with self.assertRaisesRegex(ValueError, 'missing result'):
            sessions(self.base, live, self.refs)
        manifest = {k: result[k] for k in ('run_id', 'mode', 'variant')}
        manifest.update(session_id='s1', participant='owner', data_manifest_sha256=self.refs['manifest'],
                        scientific_evaluation=True, usage_kind='measured',
                        trace_id=row['trace_id'], repeat_index=row['repeat_index'], split=row['split'])
        row.update(e2e_seconds=result['duration_seconds'],
                   **{k: result['usage'][k] for k in ('input_tokens', 'output_tokens', 'cost', 'currency', 'steps')})
        live[0].update(row)
        for part, obj in [('manifest', manifest), ('result', result), ('input', asdict(sample['case']))]:
            (self.base / f'{part}.json').write_text(json.dumps(obj))
        for name, value in {'config.json': {}, 'telemetry.json': row, 'recording.json': {},
                            'initial_corpora.json': [], 'corpora.json': []}.items():
            (self.base / name).write_text(json.dumps(value))
        for name in ('events.jsonl', 'observations.jsonl'):
            (self.base / name).write_text('')
        manifest['artifact_sha256'] = {p.name: digest(p) for p in self.base.iterdir()
            if p.name in {'input.json', 'result.json', 'config.json', 'telemetry.json', 'recording.json',
                          'initial_corpora.json', 'corpora.json', 'events.jsonl', 'observations.jsonl'}}
        (self.base / 'manifest.json').write_text(json.dumps(manifest))
        records = sessions(self.base, live, self.refs)
        self.assertEqual(quality(records, {})[sample['run_id']]['recall_at_20'], 1.)
        with self.assertRaisesRegex(ValueError, 'resources'):
            sessions(self.base, [dict(row, cost=row['cost'] + 1)], self.refs)
        with self.assertRaisesRegex(ValueError, 'resources'):
            sessions(self.base, [dict(row, e2e_seconds=row['e2e_seconds'] + 1)], self.refs)
        with self.assertRaisesRegex(ValueError, 'mismatched'):
            sessions(self.base, [dict(row, status='failed')], self.refs)
        with self.assertRaises(ValueError):
            observations(jsonl(export, [row, row]), self.refs)

    def test_masking_and_sampling_before_review(self):
        key, cards = packet(self.records, self.refs, ['first', 'second'])
        self.assertEqual(len(cards), 24)
        self.assertEqual(len(key['secondary']), 6)
        self.assertEqual(sum(key['mapping'][c]['variant'] == 'system' for c in key['secondary']), 3)
        self.assertEqual((key, cards), packet(self.records[::-1], self.refs, key['reviewers']))
        write_forms(self.base, key, cards)
        form = (self.base / 'primary.html').read_text(encoding='utf-8')
        for secret in ('"run_id"', '"variant"', '"claim_id"', '"case_id"', 'deepseek-visible-',
                       'extractive-visible-', '"repeat_index"', '"trace_id"', '"accepted":true'):
            self.assertNotIn(secret, form)
        self.assertEqual(read_json(self.base / 'private-key.json'), key)
        self.assertTrue(cards[0]['question'])
        self.assertTrue(any(c['claims'] and c['claims'][0]['links'][0]['text'] for c in cards))
        for names in (['a', ' A '], ['assistant', 'b'], ['b', self.records[0]['participant']]):
            with self.assertRaises(ValueError):
                packet(self.records, self.refs, names)

    def test_independent_assessments_and_conflicts(self):
        record = deepcopy(self.records[12])
        key, cards = packet([record], self.refs, ['alice', 'bob'])
        labels = {f'claim.{i}': True for i in range(3)}
        labels.update({f'link.{i}.0': True for i in range(3)})
        labels.update({'gold.0': True, 'gold.1': True, 'accepted': True})
        row = dict(reviewer_id='alice', packet_sha256=key['packet_sha256'], card_id=cards[0]['id'],
                   rationale='test only', labels=labels)
        first = jsonl(self.base / 'a', [row])
        other = dict(row, reviewer_id='bob', labels={**labels, 'gold.1': False, 'accepted': False})
        second = jsonl(self.base / 'b', [other])
        scored, review = assess([record], self.refs, key, first, second)
        self.assertEqual(scored[record['run_id']]['accepted'], 1)
        agreement = review['agreement']['by_kind']
        self.assertEqual(agreement['gold_coverage']['agreement'], .5)
        self.assertIsNone(agreement['claim_correctness']['cohen_kappa'])
        self.assertEqual(agreement['accepted']['disagreements'][0]['object_id'], 'accepted')
        for invalid in ([], [row], [other, other], [dict(other, labels={})], [dict(other, rationale='')],
                        [dict(other, labels={**other['labels'], 'accepted': True})],
                        [dict(other, labels={**labels, 'accepted': 1})]):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                assess([record], self.refs, key, first, jsonl(second, invalid))
        record['result']['answer'] = 'updated'
        with self.assertRaisesRegex(ValueError, 'changed'):
            assess([record], self.refs, key, first, second)

    def test_unknown_quality_is_not_zero_and_correct_refusal_is_not_failure(self):
        scores = quality(self.records, {})
        for item in self.records:
            self.assertNotIn('accepted', scores[item['run_id']])
        item = self.records[-1]
        rid = item['run_id']
        self.assertEqual(item['gold']['expected_action'], 'insufficient_evidence')
        self.assertTrue(scores[rid]['action_correct'])
        row = observation(run_id=rid, case_id=item['case_id'], stop_reason='insufficient_evidence',
                          tool_errors=0)
        data = build([row], {'by_split': {'visible': {}}}, scores)
        self.assertEqual(data['candidates'], [])
        summary = data['groups']['visible']['system']['all']
        self.assertEqual(summary['refusal']['value'], 1)
        self.assertIsNone(summary['quality']['accepted']['value'])

    def test_frozen_rubric_and_experiment_isolation(self):
        from test_kt4_integration import frozen_config
        config = frozen_config(self.base)
        path = self.base / 'experiment.json'
        config['evaluation']['rubric_sha256'] = None
        path.write_text(json.dumps(config))
        with self.assertRaisesRegex(ValueError, 'rubric'):
            references(experiment=path)
        config['evaluation']['rubric_sha256'] = digest(RUBRIC)
        path.write_text(json.dumps(config))
        refs = references(experiment=path)
        self.assertEqual(refs['experiment_sha256'], digest(path))
        export = jsonl(self.base / 'export.jsonl', [observation(experiment_id='other')])
        with self.assertRaisesRegex(ValueError, 'mixed experiments'):
            observations(export, refs)

    def test_no_private_access_without_freeze(self):
        with self.assertRaisesRegex(ValueError, 'frozen experiment'):
            references(self.base)
