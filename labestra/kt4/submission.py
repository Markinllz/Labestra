"""Verify submitted KT1–KT4 artifacts offline, without credentials or new model calls."""

import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import stat
import tempfile
from types import SimpleNamespace
import zipfile

from dataset_tools.validation import check, read_json, read_jsonl
from labestra.runner import ROOT, digest, encoded

BUNDLE = ROOT / 'runs/submission/kt4'


def extract_checked(archive, output):
    """Only regular relative files, unique names and a bounded expanded size."""
    with zipfile.ZipFile(archive) as source:
        members, names, size = [], set(), 0
        for item in source.infolist():
            name = PurePosixPath(item.filename)
            check(name.parts and not name.is_absolute() and '..' not in name.parts and '\\' not in item.filename,
                  'Unsafe archive path')
            check(str(name) not in names, 'Duplicate archive member')
            names.add(str(name))
            mode = item.external_attr >> 16
            check(not stat.S_ISLNK(mode), 'Archive links are forbidden')
            size += item.file_size
            check(size <= 128 * 1024 * 1024 and len(names) <= 10000, 'Archive exceeds verification limit')
            members.append(item)
        for item in members:
            if item.is_dir():
                continue
            target = output / item.filename
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(source.read(item))


def verify(output):
    from .artifacts import references, observations, sessions, quality
    from .review import assess
    from .dashboard import build, dashboard_page
    from .fetch import readback
    from .runner import replay_run
    from labestra.submission import build as kt3_build, BASELINE_ARCHIVE
    check(not output.exists(), 'Choose a new output directory')
    from labestra.scenarios import run as run_scenarios
    scenario_report = run_scenarios()
    check(scenario_report['passed'], 'Multistep scenario failed')
    for line in (BUNDLE / 'manifest.sha256').read_text().splitlines():
        expected, name = line.split('  ', 1)
        relative = PurePosixPath(name)
        check(not relative.is_absolute() and '..' not in relative.parts, 'Unsafe manifest path')
        check(digest(BUNDLE / name) == expected, 'Submission artifact changed: ' + name)
    with tempfile.TemporaryDirectory(prefix='labestra-offline-review-') as name:
        temporary = Path(name)
        extract_checked(BUNDLE / 'evaluation.zip', temporary)
        manifest = read_json(temporary / 'EVALUATION_MANIFEST.json')['files']
        for path, expected in manifest.items():
            relative = PurePosixPath(path)
            check(not relative.is_absolute() and '..' not in relative.parts, 'Unsafe evaluation manifest path')
            check(digest(temporary / path) == expected, 'Evaluation artifact changed')
        private = temporary / 'eval/private'
        refs = references(private, temporary / 'configs/local.kt4.frozen.json')
        export = temporary / 'runs/local/kt4-final-readback/live-export.jsonl'
        check(digest(export) == digest(BUNDLE / 'live-export.jsonl'), 'Live export differs')
        rows, counts = observations(export, refs)
        recorded = sessions(temporary / 'runs/local/kt4-final', rows, refs)
        review = temporary / 'runs/local/kt4-review'
        scores, agreement = assess(recorded, refs, read_json(review / 'private-key.json'),
                                  review / 'ratings-sabukhi.jsonl', review / 'ratings-oleg-clean.jsonl')
        expected = read_json(BUNDLE / 'report.json')
        project = expected['traces'][0]['url'].split('/traces/')[0]
        actual = build(rows, counts, quality(recorded, scores), agreement, project)
        check(actual == expected, 'Recomputed report differs')
        native = read_jsonl(temporary / 'runs/local/kt4-final-readback/langfuse-observations.jsonl')
        groups = {}
        for item in native:
            groups.setdefault(item['trace_id'], []).append(item)

        def archived(**kwargs):
            data = [SimpleNamespace(model_dump=lambda row=row, **kw: row)
                    for row in groups.get(kwargs['trace_id'], [])]
            return SimpleNamespace(data=data, meta=SimpleNamespace(cursor=None))

        archive_client = SimpleNamespace(api=SimpleNamespace(observations=SimpleNamespace(get_many=archived)))
        readback(archive_client, temporary / 'runs/local/kt4-final', temporary / 'verified-readback')
        check(digest(temporary / 'verified-readback/live-export.jsonl') == digest(export), 'Native archive differs')
        checks = {}
        for label, session, case in [('j1', 'kt4-v1-visible-system-r1', 'visible-01'),
                                     ('j2', 'kt4-v1-holdout-system-r1', 'holdout-07'),
                                     ('failure', 'kt4-v1-visible-system-r1', 'visible-19')]:
            replay_run(temporary / 'runs/local/kt4-final' / session / case, temporary / ('replay-' + label))
            checks[label] = read_json(temporary / ('replay-' + label) / 'replay-check.json')
        extract_checked(ROOT / BASELINE_ARCHIVE, temporary / 'kt3-baseline')
        baseline = next((temporary / 'kt3-baseline').glob('*/summary.json')).parent
        kt3 = kt3_build(baseline_session=baseline)
        for filename, report in kt3.items():
            if filename == 'baseline-quality.json':
                report['reproducibility'] = {'source_archive': BASELINE_ARCHIVE,
                    'source_archive_sha256': digest(ROOT / BASELINE_ARCHIVE)}
            check(report == read_json(ROOT / 'runs/submission/reports' / filename), 'KT3 report differs: ' + filename)
        output.mkdir(parents=True)
        (output / 'report.json').write_text(encoded(actual))
        (output / 'dashboard.html').write_text(dashboard_page(actual))
        receipt = {'model_calls': 0, 'network_calls': 0, 'kt3_reports_reproduced': len(kt3),
                   'kt4_runs': len(rows), 'native_observations': len(native),
                   'primary_cards': agreement['cards'], 'secondary_cards': agreement['double_reviewed'],
                   'report_matches': True, 'native_archive_matches': True, 'replays': checks}
        receipt['multistep_scenarios'] = len(scenario_report['scenarios'])
        (output / 'scenarios.json').write_text(encoded(scenario_report))
        (output / 'verification.json').write_text(encoded(receipt))
    return receipt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    try:
        receipt = verify(args.output)
        print(f"Verified {receipt['kt4_runs']} KT4 runs, {receipt['native_observations']} native observations, "
              f"{receipt['kt3_reports_reproduced']} KT3 reports; model/network calls: 0. Output: {args.output}")
    except (OSError, ValueError, KeyError, zipfile.BadZipFile) as exc:
        parser.exit(2, f'Submission verification failed: {exc}\n')


if __name__ == '__main__':
    main()
