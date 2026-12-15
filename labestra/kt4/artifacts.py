"""Read-only adapters for KT3 archives and KT4 sessions + Langfuse JSONL."""

from collections import Counter
import math
from pathlib import Path
from statistics import mean
from zipfile import ZipFile

from dataset_tools.kt4 import audit, coverage
from dataset_tools.validation import check, read_json, read_jsonl, text
from labestra.data import load_cases, load_corpora, load_fragments
from labestra.runner import ROOT, digest
from labestra.submission import ARCHIVE, BASELINE_ARCHIVE, PREFIX
from labestra.workflow import strict_json
from .metrics import action, live_metrics, search_scores

RUBRIC = Path(__file__).with_name('rubric.txt')
VERSION = 'kt4-v1'


def references(private=None, experiment=None):
    """Public by default. Check the freeze and manifest hashes before reading holdout."""
    config = read_json(experiment or ROOT / 'configs/kt4.experiment.example.json')
    settings = config['evaluation']
    seed = settings['blind_packet_seed']
    check(type(seed) is int, 'expected integer blind_packet_seed')
    if experiment:
        from .experiment import validate_frozen
        validate_frozen(ROOT, config, private=private, require_current_code=False)
        text(config['experiment_id'], 'experiment_id')
        check(config['status'] == 'frozen' and config['frozen_at_utc'] and config['repeats'] == 3
              and settings['rubric_sha256'] == digest(RUBRIC) and settings['rubric_version'] == VERSION
              and config['public_manifest_sha256'] == digest(ROOT / 'data/manifest.json'),
              'check frozen experiment, dataset and rubric')
    if private:
        check(experiment and config['private_manifest_sha256'] == digest(private / 'manifest.json'),
              'holdout requires a frozen experiment with matching private manifest')
    info = audit(ROOT, private)
    paths = [(ROOT / 'eval/visible/tasks.jsonl', ROOT / 'eval/review/gold.visible.jsonl',
              ROOT / 'data/corpora.jsonl')]
    if private:
        check(info['private']['sealed_gold']['holdout']['reviewed'] == info['private']['sealed_gold']['holdout']['cases'],
              'holdout needs reviewed gold')
        paths.append((private / 'holdout/tasks.jsonl', private / 'gold/holdout.jsonl',
                      private / 'holdout/corpora.jsonl'))
    cases, gold, corpora = {}, {}, {}
    for tasks, labels, corpus in paths:
        cases.update({c.case_id: c for c in load_cases(tasks)})
        gold.update({g['case_id']: g for g in read_jsonl(labels)})
        corpora.update({c.corpus_revision_id: c.source_ids for c in load_corpora(corpus)})
    return {'experiment_id': config['experiment_id'] if experiment else None,
            'experiment_sha256': digest(experiment) if experiment else None,
            'cases': cases, 'gold': gold, 'corpora': corpora, 'seed': seed,
            'experiment': config if experiment else None,
            'fragments': {f.fragment_id: f for f in load_fragments(ROOT / 'data/fragments.jsonl')},
            'manifest': info['public_manifest_sha256']}


def _record(result, manifest, inputs, refs):
    case = refs['cases'][result['case_id']]
    check(all(inputs[k] == getattr(case, k) for k in ('case_id', 'split', 'phase', 'question',
              'search_query', 'collection_id', 'corpus_revision_id', 'history', 'category', 'group_id')), 'input differs from frozen task')
    check(manifest['data_manifest_sha256'] == refs['manifest'] and manifest['scientific_evaluation'] is True
          and manifest['usage_kind'] == 'measured' and result['mode'] == 'live'
          and all(manifest[k] == result[k] for k in ('run_id', 'variant', 'mode')),
          'session manifest mismatch or simulated run')
    return {'run_id': result['run_id'], 'variant': result['variant'], 'split': case.split,
            'case_id': case.case_id, 'case': case, 'gold': refs['gold'][case.case_id],
            'participant': manifest['participant'], 'result': result}


def kt3_comparison(refs):
    """Compare every eligible query, not only the two overall means."""
    records, report = [], {}
    for variant, archive, prefix, name in [('baseline', BASELINE_ARCHIVE, '', 'baseline'),
                                           ('system', ARCHIVE, PREFIX, 'system-v2')]:
        saved = read_json(ROOT / f'runs/submission/reports/{name}-quality.json')
        with ZipFile(ROOT / archive) as bundle:
            base = prefix or saved['session_id'] + '/'
            summary = strict_json(bundle.read(base + 'summary.json'))
            check(summary['session_id'] == saved['session_id'] and
                  set(summary['planned_case_ids']) == set(refs['cases']), 'wrong KT3 cohort')
            cohort = []
            for cid in summary['planned_case_ids']:
                record = _record(*(strict_json(bundle.read(f'{base}{cid}/{part}.json'))
                                   for part in ('result', 'manifest', 'input')), refs)
                check(record['variant'] == variant and record['case_id'] == cid, 'wrong KT3 run')
                cohort.append(dict(record, repeat_index=1))
        records.extend(cohort)
        scores = search_scores(cohort)
        current = {r['case_id']: scores[r['run_id']] for r in cohort if r['run_id'] in scores}
        old = {r['case_id']: r for r in saved['records'] if 'recall_at_20' in r}
        metrics = {}
        for key in ('recall_at_20', 'precision_at_k'):
            value = mean(r[key] for r in current.values())
            previous = saved['quality'][key]
            different = [cid for cid in sorted(set(old) | set(current))
                         if cid not in old or cid not in current or
                         not math.isclose(current[cid][key], old[cid][key]['value'], abs_tol=1e-12)]
            metrics[key] = {'value': value, 'saved': previous['mean'], 'delta': value - previous['mean'],
                            'saved_n': previous['assessed_cases'], 'different_queries': different}
        report[variant] = {'session_id': saved['session_id'], 'n': len(current), 'queries': current,
                           'archive_sha256': digest(ROOT / archive), **metrics,
                           'precision_at_20': mean(r['precision_at_20'] for r in current.values())}
    return report, records


def observations(path, refs):
    raw = read_jsonl(path)
    excluded = Counter()
    live = []
    for row in raw:
        check(row['mode'] in ('live', 'fixture', 'replay'), 'invalid mode')
        check(row['split'] in ('dev', 'visible', 'holdout'), 'invalid split')
        if row['mode'] != 'live':
            excluded[row['mode']] += 1
        elif row['split'] == 'dev':
            excluded['dev'] += 1
        else:
            live.append(row)
    experiments = {r['experiment_id'] for r in live if 'experiment_id' in r}
    if refs['experiment_id']:
        experiments.add(refs['experiment_id'])
    check(len(experiments) <= 1, 'mixed experiments')
    experiment_id = next(iter(experiments), None)
    if experiments:
        text(experiment_id, 'experiment_id')
    ids = {c.split: [] for c in refs['cases'].values()}
    for c in refs['cases'].values():
        ids[c.split].append(c.case_id)
    accounting = coverage(ids, live)
    live_metrics(live)  # validate all SLI fields before review
    return live, {**accounting, 'excluded': dict(excluded), 'export_sha256': digest(path),
                  'experiment_id': experiment_id, 'experiment_sha256': refs['experiment_sha256']}


def sessions(directory, live, refs):
    """Join by immutable run ID, never by folder order or the best attempt."""
    traces = {r['run_id']: r for r in live}
    found = {}
    for path in sorted(directory.rglob('result.json')):
        result = read_json(path)
        rid = result['run_id']
        if rid not in traces:
            continue
        row = traces[rid]
        check(rid not in found and all(row[k] == result[k] for k in
              ('case_id', 'variant', 'mode', 'status', 'stop_reason')), 'duplicate or mismatched run')
        manifest = read_json(path.with_name('manifest.json'))
        for key in ('trace_id', 'repeat_index', 'split'):
            check(manifest.get(key) == row[key], 'mismatched trace metadata')
        resource = result['usage']
        check(row['e2e_seconds'] == result['duration_seconds'] and
              all(row[k] == resource[k] for k in ('input_tokens', 'output_tokens', 'cost', 'currency', 'steps')),
              'telemetry resources differ from saved result')
        check(row['usage_complete'] == (resource['input_tokens'] is not None and
              resource['output_tokens'] is not None and resource['cost'] is not None),
              'usage completeness mismatch')
        required = {'input.json', 'result.json', 'config.json', 'telemetry.json', 'recording.json',
                    'observations.jsonl', 'events.jsonl', 'initial_corpora.json', 'corpora.json'}
        hashes = manifest.get('artifact_sha256', {})
        check(required <= hashes.keys(), 'missing artifact hashes')
        for name, fingerprint in hashes.items():
            check(Path(name).name == name and digest(path.with_name(name)) == fingerprint, 'artifact hash mismatch')
        check(read_json(path.with_name('telemetry.json')) == row, 'export differs from recorded telemetry')
        experiment = refs.get('experiment')
        if experiment:
            check(manifest['code_revision'] == experiment['code_commit'] and
                  manifest['file_sha256'] == experiment['file_sha256'] and
                  manifest['config_sha256'] == experiment['model_config_sha256'] and
                  manifest['experiment_sha256'] == refs['experiment_sha256'] and
                  manifest['prompt_versions'] == experiment['observability']['prompt_versions'],
                  'run differs from frozen experiment')
        events = path.with_name('events.jsonl')
        if events.exists():
            check(not any(e['name'] == 'input_revised' for e in read_jsonl(events)), 'revised input')
        item = _record(result, manifest, read_json(path.with_name('input.json')), refs)
        check(item['split'] == row['split'], 'split mismatch')
        text(manifest['session_id'], 'session_id')
        check(row.get('session_id', manifest['session_id']) == manifest['session_id'], 'session mismatch')
        found[rid] = dict(item, session_id=manifest['session_id'],
                          repeat_index=row['repeat_index'], trace_id=row['trace_id'])
    check(found.keys() == traces.keys(), 'missing result for exported run')
    return [found[key] for key in sorted(found)]


def quality(records, ratings):
    search = search_scores(records)
    scores = {}
    for item in records:
        rid, gold = item['run_id'], item['gold']
        scores[rid] = {'action_correct': action(item['result'], item['case'].phase) == gold['expected_action']}
        if rid in search:
            scores[rid].update(search[rid])
        elif gold['expected_action'] == 'search':
            scores[rid]['empty_gold'] = True
        if rid in ratings:
            scores[rid].update(ratings[rid])
    return scores
