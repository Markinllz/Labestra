"""Freeze/check code, prompts, rubric, model configuration and dataset manifests."""

import argparse
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import subprocess

from dataset_tools.kt4 import audit
from dataset_tools.validation import check
from labestra.runner import ROOT, check_public_config, digest, encoded


SOURCES = ('labestra', 'dataset_tools')


def code_hashes(root):
    paths = [p for directory in SOURCES for p in (root / directory).rglob('*.py')]
    paths += list((root / 'prompts').glob('*.txt'))
    paths += [root / name for name in ('pyproject.toml', 'uv.lock', 'labestra/kt4/rubric.txt')]
    return {str(p.relative_to(root)): digest(p) for p in sorted(paths)}


def resolve(root, path):
    path = Path(path)
    return path if path.is_absolute() else root / path


def model_config(root, config):
    path = resolve(root, config['model_config'])
    value = json.loads(path.read_text(encoding='utf-8'))
    check_public_config(value)
    return path, value


def validate_frozen(root, config, *, private=None, require_current_code=True):
    root = Path(root)
    check(config.get('status') == 'frozen', 'Experiment must be frozen')
    check(isinstance(config.get('frozen_at_utc'), str), 'Actual freeze timestamp required')
    stamp = datetime.fromisoformat(config['frozen_at_utc'].replace('Z', '+00:00'))
    check(stamp.tzinfo is not None, 'Freeze timestamp must have a timezone')
    check(config['repeats'] == 3 and type(config['repeats']) is int, 'Expected three repeats')
    check(config['baseline_policy'] == 'extractive-v1', 'Unsupported baseline policy')
    check(config['evaluation']['j1_selection_policy'] in ('top3', 'operator'), 'Fix J1 selection policy')
    check(config['public_manifest_sha256'] == digest(root / 'data/manifest.json'), 'Public manifest changed')
    check(config['reviewed_gold_sha256'] == {split: digest(root / f'eval/review/gold.{split}.jsonl')
          for split in ('dev', 'visible')}, 'Reviewed gold changed')
    check(config['evaluation']['rubric_version'] == 'kt4-v1' and
          config['evaluation']['rubric_sha256'] == digest(root / 'labestra/kt4/rubric.txt'), 'rubric changed')
    check(type(config['evaluation']['blind_packet_seed']) is int, 'Invalid packet seed')
    versions = config['observability']['prompt_versions']
    check(set(versions) == {'plan', 'answer'}, 'Fix both prompt versions')
    for name, spec in versions.items():
        check(isinstance(spec['name'], str) and spec['name'].strip() and
              type(spec['version']) is int and spec['version'] > 0 and
              spec['sha256'] == digest(root / 'prompts' / (name + '.txt')), 'Invalid prompt version/hash')
    if require_current_code:
        path, live = model_config(root, config)
        check(config['model_config_sha256'] == digest(path), 'Model config changed')
    else:
        body = config.get('model_config_content')
        check(isinstance(body, str) and hashlib.sha256(body.encode('utf-8')).hexdigest() ==
              config['model_config_sha256'], 'Missing or changed archived model config')
        live = json.loads(body)
        check_public_config(live)
    check(live['mode'] == 'live' and live['model']['model_id'] and live['model']['base_url'], 'Set live model')
    check(live['workflow']['token_bound_verified'] is True, 'Verify token reservation policy on dev')
    check(live['pricing']['currency'] == live['limits']['currency'] and
          all(type(live['pricing'][k]) in (int, float) and math.isfinite(live['pricing'][k]) and live['pricing'][k] > 0
              for k in ('input_per_1000', 'output_per_1000')) and
          live['pricing']['verified_on'] and live['pricing']['source'], 'Verify pricing')
    check(type(live['session_max_cost']) in (int, float) and math.isfinite(live['session_max_cost']) and live['session_max_cost'] > 0,
          'Set session budget')
    import re
    check(isinstance(config.get('code_commit'), str) and
          re.fullmatch(r'[0-9a-f]{40}', config['code_commit']) and
          isinstance(config.get('file_sha256'), dict) and config['file_sha256'],
          'Fix code revision and file hashes')
    if require_current_code:
        revision = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=root, text=True).strip()
        check(config['code_commit'] == revision and config['file_sha256'] == code_hashes(root), 'Code changed')
    if private:
        private = Path(private)
        check(config['private_manifest_sha256'] == digest(private / 'manifest.json'), 'Private manifest changed')
        info = audit(root, private)
        check(info['private']['sealed_gold']['holdout']['reviewed'] == info['private']['sealed_gold']['holdout']['cases'],
              'Holdout needs reviewed gold')
    return live


def freeze(root, draft, output, private=None):
    check(not Path(output).exists(), 'Freeze output already exists')
    # No re-dating or retrospective rewriting. Public release and data content stay intact.
    config = json.loads(Path(draft).read_text(encoding='utf-8'))
    dirty = subprocess.check_output(['git', 'status', '--porcelain'], cwd=root, text=True).strip()
    check(not dirty, 'Commit source changes before freezing the experiment')
    info = audit(root, private)
    path, live = model_config(root, config)
    config.update(status='frozen', frozen_at_utc=datetime.now(timezone.utc).isoformat(),
                  code_commit=subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=root, text=True).strip(),
                  file_sha256=code_hashes(root), model_config_sha256=digest(path),
                  model_config_content=path.read_bytes().decode('utf-8'),
                  public_manifest_sha256=info['public_manifest_sha256'],
                  reviewed_gold_sha256={s: digest(root / f'eval/review/gold.{s}.jsonl') for s in ('dev', 'visible')})
    if private:
        config['private_manifest_sha256'] = info['private']['manifest_sha256']
    config['evaluation']['rubric_sha256'] = digest(root / 'labestra/kt4/rubric.txt')
    validate_frozen(root, config, private=private)
    Path(output).parent.mkdir(parents=True, exist_ok=True)
    with Path(output).open('x', encoding='utf-8') as stream:
        stream.write(encoded(config))
    return config


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--draft', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--private', type=Path)
    args = parser.parse_args()
    try:
        freeze(ROOT, args.draft, args.output, args.private)
        print(args.output)
    except (ValueError, KeyError, OSError, TypeError):
        parser.exit(2, 'Freeze failed: check code, manifests, prompts, pricing, rubric and reviewed gold locally.\n')


if __name__ == '__main__':
    main()
