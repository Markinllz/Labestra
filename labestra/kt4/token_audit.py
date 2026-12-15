"""Compare byte reservations, the selected model tokenizer and provider usage."""

import argparse
import json
from pathlib import Path

from dataset_tools.validation import check, read_json
from labestra.llm import input_bound
from labestra.runner import encoded


def token_estimator(model_id):
    import tiktoken
    name = model_id.split('/')[-1]
    check(name.startswith(('gpt-4.1', 'gpt-4o')), 'Use the actual tokenizer for the selected model')
    encoding = tiktoken.encoding_for_model(name)
    def count(messages):
        # Documented chat framing estimate, not the provider's measured bill.
        return 3 + sum(3 + len(encoding.encode(m['role'])) + len(encoding.encode(m['text'])) for m in messages)
    return count, encoding.name


def audit(sessions, model_id, counter, tokenizer_name, *, preflight=False):
    rows = []
    for path in sorted(sessions.rglob('recording.json')):
        config = read_json(path.with_name('config.json'))
        source_mode = read_json(path.with_name('manifest.json'))['mode']
        check(source_mode == ('fixture' if preflight else 'live'), 'Use fixture only for explicit preflight')
        calls = read_json(path)['calls']
        fragments = []
        for call in calls:
            if call['kind'] == 'tool' and call['name'] == 'read_fragments' and not call['error']:
                fragments = call['response']
            if call['kind'] != 'model':
                continue
            request = call['request']
            check(preflight or request['model_id'] == model_id, 'Mixed model/tokenizer audit')
            messages = request['messages']
            reply = {} if preflight else (call['response'] or (call['error'] or {}).get('completion') or {})
            row = {'run': path.parent.name, 'sequence': call['sequence'], 'prompt': call['name'],
                   'byte_reservation': request.get('input_token_bound', input_bound(messages)), 'tokenizer_estimate': counter(messages),
                   'actual_input_tokens': reply.get('input_tokens'), 'model_version': reply.get('model_version')}
            if request.get('response_format') == 'json_schema':
                row['native_schema_reservation'] = row['byte_reservation'] - input_bound(messages)
                row['tokenizer_note'] = 'Text-only framing estimate; native schema is additionally reserved in bytes.'
            if row['actual_input_tokens'] is not None:
                row['byte_overestimate'] = row['byte_reservation'] - row['actual_input_tokens']
                row['tokenizer_error'] = row['tokenizer_estimate'] - row['actual_input_tokens']
            if call['name'] == 'answer':
                payload = json.loads(messages[-1]['text'])
                included, alternative = [], []
                cap = config['workflow']['max_input_tokens_per_call']
                for fragment in fragments:
                    entry = {k: fragment[k] for k in ('fragment_id', 'source_id', 'location', 'snapshot_sha256', 'text')}
                    for target, estimator in ((included, input_bound), (alternative, counter)):
                        probe = {**payload, 'fragments': target + [entry]}
                        candidate = [messages[0], {'role': 'user', 'text': json.dumps(probe, ensure_ascii=False)}]
                        extra = row.get('native_schema_reservation', 0)
                        if estimator(candidate) + extra + 128 <= cap:
                            target.append(entry)
                row.update(available_fragments=len(fragments), included_by_bytes=len(included),
                           fits_by_tokenizer_estimate=len(alternative))
            rows.append(row)
    check(rows, 'No recorded model calls')
    return {'model_id': model_id, 'tokenizer': tokenizer_name, 'records': rows,
            'mode': 'preflight' if preflight else 'live-audit',
            'reservation_covers_tokenizer_sample': all(r['byte_reservation'] >= r['tokenizer_estimate'] for r in rows),
            'policy': 'Tokenizer count includes estimated framing; provider usage is measured separately. '
                      'Experiment reservations remain the conservative byte policy.'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--sessions', type=Path, required=True)
    parser.add_argument('--model-id', required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--preflight', action='store_true', help='Count fixture request text with the selected model tokenizer; no measured usage')
    args = parser.parse_args()
    try:
        check(not args.output.exists(), 'Choose a new output file')
        counter, name = token_estimator(args.model_id)
        result = audit(args.sessions, args.model_id, counter, name, preflight=args.preflight)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        with args.output.open('x', encoding='utf-8') as stream:
            stream.write(encoded(result))
        print(args.output)
    except (ValueError, KeyError, OSError):
        parser.exit(2, 'Token audit failed; check model, tokenizer and recordings.\n')


if __name__ == '__main__':
    main()
