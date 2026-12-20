"""Shared KT4 baseline/system runner, structured traces and strict offline replay."""

import argparse
import asyncio
from dataclasses import asdict, replace
import hashlib
import json
from pathlib import Path
import signal
import subprocess
import platform
import sqlite3
from importlib.metadata import version
from types import SimpleNamespace

from dataset_tools.validation import check, read_json
from labestra.baseline import run_extractive
from labestra.data import load_cases, load_corpora
from labestra.llm import FixtureModel
from labestra.runner import ROOT, Console, encoded, prepare, publish, safe_id, digest, check_public_config
from labestra.schemas import Corpus, Limits
from labestra.workflow import WorkflowServices, run_system_async
from labestra.workflow_runtime import StopRun
from .contracts import RunMetadata
from .experiment import code_hashes, resolve, validate_frozen
from .prompts import load as load_prompts
from .replay import clean, Recording, ReplaySession
from .runtime import ExecutionRuntime
from .sdk_model import SDKModel
from .telemetry import Telemetry, client_from_env


def fixed_interaction(event, payload):
    if event == 'confirm_plan':
        return {'action': 'confirm'}
    if event == 'select_sources':
        return {'action': 'select', 'source_ids': payload['source_ids'][:3]}
    return {}


def interaction(rt, callback):
    def invoke(event, payload):
        start = rt.clock()
        with rt.telemetry.span(event, {'input': payload, 'state_read': rt.snapshot()}) as obs:
            if rt.replay:
                call = rt.replay.consume(kind='interaction', name=event, request=payload)
                if call.error:
                    raise StopRun(call.error['status'], call.error['code'])
                reply = call.response
            else:
                try:
                    reply = callback(event, payload)
                except StopRun as exc:
                    rt.recording.add('interaction', event, payload,
                                     error={'status': exc.status, 'code': exc.reason}, duration=rt.clock() - start)
                    raise
            elapsed = rt.clock() - start
            rt.recording.add('interaction', event, payload, reply, duration=elapsed)
            if getattr(callback, 'is_human', False):
                rt.human_wait_seconds += elapsed
            obs.update(output={'reply': reply, 'state_write': rt.snapshot()})
            return reply
    return invoke


def export_row(meta, result, rt, experiment_id):
    return {**asdict(meta), 'experiment_id': experiment_id, 'trace_id': rt.telemetry.trace_id,
            'status': result.status, 'stop_reason': result.stop_reason,
            'e2e_seconds': result.duration_seconds, 'human_wait_seconds': rt.human_wait_seconds,
            'ttft_seconds': rt.ttfts if meta.variant == 'system' else None,
            'steps': rt.steps, 'tool_attempts': rt.search_calls + rt.read_calls,
            'tool_errors': sum(e.event_type == 'error' and e.name != 'llm' for e in rt.events),
            'input_tokens': result.usage.input_tokens, 'output_tokens': result.usage.output_tokens,
            'cost': result.usage.cost, 'currency': result.usage.currency,
            'usage_complete': rt.measurement_complete, 'escalated': False}


async def run_one(case, config, metadata, raw, corpora, *, model=None, client=None,
                  callback=fixed_interaction, replay=None, prompt_texts=None, prompt_clients=None,
                  experiment_id='dev', allow_holdout=False, cancelled=lambda: False):
    recording = Recording()
    telemetry = Telemetry(metadata, client=client, experiment_id=experiment_id)
    rt = ExecutionRuntime(metadata.run_id, case.limits,
        mode=config['mode'] if metadata.variant == 'system' else 'fixture',
        pricing=config.get('pricing'), cancelled=cancelled, telemetry=telemetry,
        recording=recording, replay=replay, prompt_texts=prompt_texts, prompt_clients=prompt_clients,
        allow_holdout=allow_holdout, structured_output=config.get('model', {}).get('structured_output', 'json_object'))
    services = WorkflowServices(rt, model, corpora, interaction(rt, callback))
    tools = rt.wrap_search(raw)
    if hasattr(callback, 'bind'):
        callback.bind(rt, tools)
    initial = [asdict(c) for c in corpora.values()]
    with telemetry.span('request', {'case': asdict(case), 'limits': asdict(case.limits),
                                    'state_read': {'corpus_revision_id': case.corpus_revision_id}}) as span:
        if metadata.variant == 'baseline':
            result = run_extractive(case, tools, config, metadata.run_id, services=services)
        else:
            result = await run_system_async(case, tools, config, metadata.run_id, services=services)
        if cancelled() or rt.duration >= case.limits.timeout_seconds:
            stopped = cancelled()
            result = replace(result, status='cancelled' if stopped else 'budget_exceeded',
                             stop_reason='user_cancelled' if stopped else 'timeout_seconds',
                             claims=[], corpus_revision_id=None)
            services.created_corpora.clear()
        result = replace(result, mode=metadata.mode, duration_seconds=rt.duration,
                         human_active_seconds=rt.human_wait_seconds if getattr(callback, 'is_human', False) else None)
        row = export_row(metadata, result, rt, experiment_id)
        if result.status in ('failed', 'budget_exceeded', 'cancelled'):
            span.update(level='ERROR' if result.status == 'failed' else 'WARNING',
                        status_message=result.stop_reason)
        span.update(output={'result': asdict(result), 'telemetry': row, 'state_write': {'corpora': [asdict(c) for c in services.created_corpora]},
                            'resources': rt.snapshot()})
    if replay:
        replay.assert_exhausted()
    row = export_row(metadata, result, rt, experiment_id)
    payload = {'input.json': encoded(asdict(case)), 'config.json': encoded(config),
               'result.json': encoded(asdict(result)), 'recording.json': encoded(recording.payload()),
               'initial_corpora.json': encoded(initial),
               'corpora.json': encoded([asdict(c) for c in services.created_corpora]),
               'events.jsonl': jsonl([asdict(e) for e in rt.events]),
               'observations.jsonl': jsonl(telemetry.observations),
               'telemetry.json': encoded(row)}
    return result, row, payload


def jsonl(rows):
    return ''.join(json.dumps(clean(row), ensure_ascii=False, allow_nan=False) + '\n' for row in rows)


async def execute(args, root=ROOT):
    fixture = args.fixture
    check(not fixture or args.split == 'dev', 'Fixtures are restricted to dev')
    experiment = read_json(args.experiment) if args.experiment else None
    check(args.split == 'dev' or experiment is not None, 'Freeze experiment before visible/holdout')
    if experiment:
        config = validate_frozen(root, experiment, private=args.private if args.split == 'holdout' else None)
        config_path = resolve(root, experiment['model_config'])
        check(not fixture, 'Frozen experiments cannot use fixtures')
    else:
        config_path = resolve(root, args.config)
        config = read_json(config_path)
        check_public_config(config)
    check(config['mode'] == ('fixture' if fixture else 'live'), 'Explicit fixture/live config required')
    check(args.split != 'holdout' or (args.private and experiment), 'Explicit private package and freeze required')
    # Validate public inputs and collection_id before creating any provider client.
    raw, corpora, cases, sources, manifest, warnings = prepare(root, config,
        'eval/' + ('dev' if args.split == 'holdout' else args.split) + '/tasks.jsonl')
    client = None
    try:
        if args.split == 'holdout':
            cases = load_cases(args.private / 'holdout/tasks.jsonl')
            corpora.update({c.corpus_revision_id: c for c in load_corpora(args.private / 'holdout/corpora.jsonl')})
        if args.case_id:
            wanted = set(args.case_id)
            check(wanted <= {c.case_id for c in cases}, 'Unknown case ID')
            cases = [c for c in cases if c.case_id in wanted]
        check(cases, 'Empty task list')
        session_id = safe_id(args.session_id)
        output = Path(args.output) / session_id
        check(not output.exists(), 'Session already exists')
        limits = Limits(**config['limits'])
        prompts = {n: (root / 'prompts' / (n + '.txt')).read_text(encoding='utf-8') for n in ('plan', 'answer')}
        versions = (experiment or config).get('observability', {}).get('prompt_versions', {})
        clients = {}
        if not fixture:
            client = client_from_env()
            prompts, clients = load_prompts(client, root, versions)
            check(config['workflow']['token_bound_verified'] is True, 'Verify token reservation policy on dev')
            if args.variant == 'system':
                import os
                check(os.environ.get('LABESTRA_API_KEY'), 'LABESTRA_API_KEY missing')
            check(type(config['session_max_cost']) in (int, float) and config['session_max_cost'] > 0,
                  'Set positive session budget')
        fixed = ((experiment or {}).get('evaluation', {}).get('j1_selection_policy') or args.j1_policy) == 'top3'
        interrupted = [False]
        previous = signal.getsignal(signal.SIGINT)
        signal.signal(signal.SIGINT, lambda *_: interrupted.__setitem__(0, True))
        rows, results = [], []
        cost = 0.
        try:
            for original in cases:
                if interrupted[0]:
                    break
                actual_limits = limits
                if not fixture and args.variant == 'system':
                    remaining = config['session_max_cost'] - cost
                    if remaining <= 0:
                        break
                    actual_limits = replace(limits, max_cost=min(limits.max_cost, remaining))
                case = replace(original, limits=actual_limits)
                run_id = safe_id(session_id + '-' + case.case_id)
                meta = RunMetadata(session_id, run_id, case.case_id, args.variant, args.split,
                                   args.repeat, 'fixture' if fixture else 'live')
                if args.variant == 'baseline':
                    model = None
                elif fixture:
                    from labestra.workflow_demo import technical_reply
                    model = FixtureModel([{'action': 'plan', 'text': 'Technical plan.'}]
                                         if case.phase == 'J1' else [technical_reply])
                else:
                    model = SDKModel(config['model']['model_id'], config['model']['base_url'])
                callback = fixed_interaction
                if not fixed and args.variant == 'system':
                    # Console is attached after runtime creation through a late-bound adapter.
                    # run_one accepts a factory to preserve one shared Runtime.
                    callback = console_factory(sources, raw, case, config)
                result, row, payload = await run_one(case, config, meta, raw, corpora, model=model,
                    client=client, callback=callback, experiment_id=(experiment or {}).get('experiment_id', 'dev'),
                    prompt_texts=prompts, prompt_clients=clients, allow_holdout=args.split == 'holdout',
                    cancelled=lambda: interrupted[0])
                hashes = {name: hashlib.sha256(body.encode()).hexdigest() for name, body in payload.items()}
                record_manifest = {**asdict(meta), 'trace_id': row['trace_id'], 'experiment_id': row['experiment_id'],
                    'participant': args.participant, 'data_manifest_sha256': digest(root / 'data/manifest.json'),
                    'dataset_version': manifest['dataset_version'], 'config_sha256': digest(config_path),
                    'experiment_sha256': digest(args.experiment) if args.experiment else None,
                    'scientific_evaluation': not fixture, 'usage_kind': 'synthetic_fixture' if fixture else 'measured',
                    'code_revision': subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=root, text=True).strip(),
                    'file_sha256': code_hashes(root), 'artifact_sha256': hashes,
                    'prompt_versions': versions, 'prompt_texts': prompts, 'diagnostics': warnings,
                    'model_id': model.model_id if model else None,
                    'python': platform.python_version(), 'sqlite': sqlite3.sqlite_version,
                    'package_versions': {p: version(p) for p in ('openai', 'pydantic', 'langfuse', 'ir-measures', 'tiktoken', 'tenacity')},
                    'temperature': config['workflow']['temperature'], 'seed': None,
                    'seed_note': 'No provider seed is assumed; repeated outputs may differ.',
                    'baseline_policy': 'extractive-v1' if args.variant == 'baseline' else None,
                    'j1_selection_policy': 'top3' if fixed else 'operator'}
                payload['manifest.json'] = encoded(clean(record_manifest))
                import os
                secrets = [os.environ.get(k) for k in ('LABESTRA_API_KEY', 'LANGFUSE_SECRET_KEY', 'LANGFUSE_PUBLIC_KEY')]
                check(not any(secret and secret in body for secret in secrets for body in payload.values()),
                      'Secret found in run artifact; refusing publication')
                # The request is finalized inside run_one; publication is an atomic commit.
                # An interrupt after finalization stops the next case, not an already completed response.
                publish(output / case.case_id, payload)
                rows.append(row)
                results.append(asdict(result))
                print(case.case_id, result.status, result.stop_reason, flush=True)
                if not fixture and args.variant == 'system':
                    if result.usage.cost is None:
                        break
                    cost += result.usage.cost
        finally:
            signal.signal(signal.SIGINT, previous)
        output.mkdir(parents=True, exist_ok=True)
        (output / 'live-export.jsonl').write_text(jsonl(rows), encoding='utf-8')
        (output / 'summary.json').write_text(encoded({'session_id': session_id,
            'planned_case_ids': [c.case_id for c in cases], 'planned': len(cases),
            'recorded': len(results), 'results': results, 'known_cost': cost,
            'usage_unknown': sum(not r['usage_complete'] for r in rows)}), encoding='utf-8')
        if client:
            client.flush()
        print(output)
        return int(len(results) != len(cases) or any(r['status'] in ('failed', 'budget_exceeded', 'cancelled')
                                                   or r['usage']['cost'] is None for r in results))
    finally:
        raw.close()
        if client:
            client.shutdown()


def console_factory(sources, raw, case, config):
    # Bound by run_one after it creates the budget and tracked tools.
    def callback(event, payload):
        return callback.console(event, payload)
    callback.bind = lambda rt, tools: setattr(callback, 'console', Console(
        rt, sources, tools, case, config['baseline']['human_time_limit_seconds']))
    callback.is_human = True
    return callback


def replay_run(directory, output):
    from labestra.data import load_cases
    original = read_json(directory / 'result.json')
    manifest = read_json(directory / 'manifest.json')
    for name, expected in manifest['artifact_sha256'].items():
        check(digest(directory / name) == expected, 'Recorded artifact changed')
    config = read_json(directory / 'config.json')
    # Preserve the resolved per-case limits and all frozen inputs.
    raw_case = read_json(directory / 'input.json')
    from labestra.schemas import Case
    case = Case(**{**raw_case, 'limits': Limits(**raw_case['limits'])})
    meta = RunMetadata(manifest['session_id'], original['run_id'], case.case_id,
                       original['variant'], case.split, manifest['repeat_index'], 'replay')
    replay = ReplaySession(directory / 'recording.json')
    corpora = {c['corpus_revision_id']: Corpus(**c) for c in read_json(directory / 'initial_corpora.json')}
    model = SimpleNamespace(mode=config['mode'], model_id=manifest.get('model_id') or config.get('model', {}).get('model_id'))
    if original['variant'] == 'system' and config['mode'] == 'fixture':
        model.model_id = 'fixture/scripted-v1'
    class NoTools:
        _timeout = config['search']['timeout_seconds']
        def __getattr__(self, name):
            if name in ('search_sources', 'search_fragments', 'read_fragments'):
                def forbidden(*args):
                    raise AssertionError('Replay must never call a real tool')
                return forbidden
            raise AttributeError(name)
    result, row, payload = asyncio.run(run_one(case, config, meta, NoTools(), corpora, model=model,
        replay=replay, prompt_texts=manifest['prompt_texts'], allow_holdout=case.split == 'holdout',
        experiment_id=manifest['experiment_id']))
    actual = asdict(result)
    keys = ('status', 'answer', 'claims', 'limitations', 'evidence_status', 'stop_reason',
            'retrieved_source_ids', 'corpus_revision_id', 'usage')
    check(all(actual[k] == original[k] for k in keys), 'Replay outcome differs from recorded run')
    payload['replay-check.json'] = encoded({'matched': True, 'source_manifest_sha256': digest(directory / 'manifest.json'),
                                           'fields': list(keys), 'network_calls': 0})
    publish(output, payload)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    run = sub.add_parser('run')
    run.add_argument('--variant', choices=('baseline', 'system'), required=True)
    run.add_argument('--split', choices=('dev', 'visible', 'holdout'), default='dev')
    run.add_argument('--config', default='configs/kt4.fixture.json')
    run.add_argument('--experiment', type=Path)
    run.add_argument('--private', type=Path)
    run.add_argument('--session-id', required=True)
    run.add_argument('--repeat', type=int, choices=(1, 2, 3), default=1)
    run.add_argument('--participant', required=True)
    run.add_argument('--case-id', action='append')
    run.add_argument('--fixture', action='store_true')
    run.add_argument('--j1-policy', choices=('top3', 'operator'), default='top3')
    run.add_argument('--output', default='runs/local/kt4')
    replay = sub.add_parser('replay')
    replay.add_argument('--run', type=Path, required=True)
    replay.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.command == 'replay':
            replay_run(args.run, args.output)
            print(args.output)
            return 0
        return asyncio.run(execute(args))
    except (ValueError, KeyError, OSError, TypeError):
        parser.exit(2, 'KT4 preparation failed. Check config, freeze, package and access locally.\n')


if __name__ == '__main__':
    raise SystemExit(main())
