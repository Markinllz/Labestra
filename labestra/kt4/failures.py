"""Collect trace evidence for three actual failures selected in the quality report."""

import argparse
import json
from pathlib import Path

from dataset_tools.validation import check, read_json, read_jsonl
from labestra.runner import digest, encoded


RECOMMENDATIONS = {
    'invalid_model_output': 'Проверить схему и ответ в generation; исправлять формат одним repair в общем бюджете.',
    'usage_unknown': 'Сверить расход с провайдером и формат финального usage; не повторять платный вызов вслепую.',
    'max_steps': 'Проверить число попыток и переходы; сократить лишние шаги без снятия общего лимита.',
    'llm_timeout': 'Сопоставить время generation с deadline; проверить закрытие запроса и хвост задержки.',
}


def collect(report, sessions):
    candidates = report['candidates']
    check(len(candidates) == 3, 'Need three actual distinct failure candidates')
    check(len({(r['split'], r['case_id']) for r in candidates}) == 3, 'Choose distinct cases')
    paths = {read_json(p)['run_id']: p.parent for p in sessions.rglob('result.json')}
    analyses = []
    for case in candidates:
        directory = paths[case['run_id']]
        manifest = read_json(directory / 'manifest.json')
        check(manifest['mode'] == 'live' and manifest['trace_id'] == case['trace_id'], 'Actual live trace required')
        observations = read_jsonl(directory / 'observations.jsonl')
        check(manifest['artifact_sha256']['observations.jsonl'] == digest(directory / 'observations.jsonl'),
              'Trace evidence changed')
        relevant = [o for o in observations if o.get('level') == 'ERROR']
        if not relevant:
            relevant = [o for o in observations if o['type'] == 'generation']
        if not relevant:
            # Extractive baseline has no generations. Its actual decision and
            # quotes are recorded by extractive_answer; keep that evidence.
            relevant = [o for o in observations
                        if o['name'] == 'extractive_answer' and o.get('output') is not None]
        check(relevant, 'Trace lacks evidence; improve instrumentation before claiming a cause')
        selected = relevant[-1]
        reason = case['reason']
        analyses.append({**case, 'observation_id': selected['id'], 'step': selected['name'],
            'observed_input': selected['input'], 'observed_output': selected.get('output'),
            'observed_metadata': selected.get('metadata'),
            'source_manifest_sha256': digest(directory / 'manifest.json'),
            'recommendation': RECOMMENDATIONS.get(reason,
                'Сопоставить контекст, утверждения и оценки проверяющих; проверить извлечение и существенные условия вывода. '
                'Этот сигнал сам по себе не доказывает, что модель проигнорировала контекст.')})
    return analyses


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--report', type=Path, required=True)
    parser.add_argument('--sessions', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    try:
        check(not args.output.exists(), 'Choose a new evidence file')
        rows = collect(read_json(args.report), args.sessions)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(encoded({'analyses': rows}), encoding='utf-8')
        print(args.output)
    except (ValueError, KeyError, OSError):
        parser.exit(2, 'Cannot collect three verified failures from this cohort.\n')


if __name__ == '__main__':
    main()
