"""Publish local prompts or load exact, hash-checked Langfuse versions."""

import argparse
import hashlib
from pathlib import Path

from dataset_tools.validation import check, read_json
from labestra.runner import ROOT, encoded
from .telemetry import client_from_env


def load(client, root, versions):
    check(set(versions) == {'plan', 'answer'}, 'Set both numeric Langfuse prompt versions')
    texts, clients = {}, {}
    for key, spec in versions.items():
        check(type(spec['version']) is int and spec['version'] > 0, 'Numeric prompt version required')
        prompt = client.get_prompt(spec['name'], version=spec['version'], type='text',
                                   cache_ttl_seconds=0, max_retries=0)
        check(prompt.version == spec['version'] and isinstance(prompt.prompt, str), 'Wrong prompt version/type')
        actual = hashlib.sha256(prompt.prompt.encode('utf-8')).hexdigest()
        local = hashlib.sha256((root / 'prompts' / (key + '.txt')).read_bytes()).hexdigest()
        check(actual == spec['sha256'] == local, 'Langfuse prompt differs from frozen local text')
        texts[key], clients[key] = prompt.prompt, prompt
    return texts, clients


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('publish', 'check'))
    parser.add_argument('--output', type=Path)
    parser.add_argument('--versions', type=Path)
    args = parser.parse_args()
    client = None
    try:
        if args.command == 'publish':
            check(args.output and not args.output.exists(), 'Choose a new local output path')
            client = client_from_env()
            versions = {}
            for name in ('plan', 'answer'):
                text = (ROOT / 'prompts' / (name + '.txt')).read_text(encoding='utf-8')
                prompt = client.create_prompt(name='labestra-' + name, type='text', prompt=text,
                                               tags=['labestra'], commit_message='Versioned J1/J2 workflow')
                versions[name] = {'name': prompt.name, 'version': prompt.version,
                                 'sha256': hashlib.sha256(text.encode()).hexdigest()}
            args.output.parent.mkdir(parents=True, exist_ok=True)
            with args.output.open('x', encoding='utf-8') as stream:
                stream.write(encoded(versions))
            print(args.output)
        else:
            check(args.versions, '--versions is required')
            client = client_from_env()
            load(client, ROOT, read_json(args.versions))
            print('Both pinned prompt versions match local texts')
    except (ValueError, KeyError, TypeError, OSError):
        parser.exit(2, 'Prompt operation failed; check local settings and Langfuse access.\n')
    finally:
        if client:
            client.shutdown()


if __name__ == '__main__':
    main()
