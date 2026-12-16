"""Read back native Langfuse observations and verify a local live cohort."""

import argparse
from datetime import datetime, timedelta
from types import SimpleNamespace
import json
import re
from pathlib import Path

from dataset_tools.validation import check, read_json, read_jsonl
from labestra.runner import encoded, digest
from .replay import clean
from .runner import jsonl
from .telemetry import client_from_env


FIELDS = 'core,basic,time,io,metadata,model,usage,prompt,metrics,trace_context'


def fetch_trace(client, trace_id):
    rows, seen, cursor = [], set(), None
    while True:
        page = client.api.observations.get_many(trace_id=trace_id, fields=FIELDS,
                                                 limit=1000, cursor=cursor)
        for item in page.data:
            raw = item.model_dump(mode='json', by_alias=False)
            # Some SDK releases serialize aliases even with by_alias=False.
            # Normalize only envelope keys; preserve user input/output/metadata.
            rows.append({re.sub(r'(?<!^)(?=[A-Z])', '_', key).lower(): value
                         for key, value in raw.items()})
        cursor = page.meta.cursor
        if not cursor:
            break
        check(cursor not in seen, 'Repeated Langfuse pagination cursor')
        seen.add(cursor)
    check(rows and all(o['trace_id'] == trace_id for o in rows), 'Trace not ingested yet or wrong trace')
    ids = {o['id'] for o in rows}
    check(len(ids) == len(rows), 'Duplicate observations')
    check(all(o['parent_observation_id'] is None or o['parent_observation_id'] in ids
              or o.get('is_root_observation') is True for o in rows),
          'Incomplete trace hierarchy')
    return rows


def bulk_client(client, paths):
    """Fetch a bounded cohort in a few cursor pages instead of one query per trace."""
    bounds, wanted = [], set()
    for path in paths:
        row = read_json(path)
        if row['mode'] != 'live':
            continue
        manifest = read_json(path.with_name('manifest.json'))
        local = path.with_name('observations.jsonl')
        check(manifest['artifact_sha256']['observations.jsonl'] == digest(local), 'Local observations changed')
        wanted.add(row['trace_id'])
        bounds.extend(datetime.fromisoformat(o['started_at_utc']) for o in read_jsonl(local))
    check(bounds and all(t.tzinfo is not None for t in bounds), 'Actual observation timestamps required')
    groups, cursor, seen = {}, None, set()
    while True:
        page = client.api.observations.get_many(fields=FIELDS, limit=1000, cursor=cursor,
            from_start_time=min(bounds) - timedelta(seconds=1),
            to_start_time=max(bounds) + timedelta(seconds=2))
        for item in page.data:
            raw = item.model_dump(mode='json', by_alias=False)
            trace_id = raw.get('trace_id', raw.get('traceId'))
            if trace_id in wanted:
                groups.setdefault(trace_id, []).append(item)
        cursor = page.meta.cursor
        if not cursor:
            break
        check(cursor not in seen, 'Repeated Langfuse pagination cursor')
        seen.add(cursor)

    def get_many(*, trace_id, **kwargs):
        return SimpleNamespace(data=groups.get(trace_id, []), meta=SimpleNamespace(cursor=None))

    # The same per-trace hierarchy and exact output checks remain in readback.
    return SimpleNamespace(api=SimpleNamespace(observations=SimpleNamespace(get_many=get_many)))


def readback(client, sessions, output, *, bulk=False):
    check(not output.exists(), 'Choose a new export directory')
    records, native = [], []
    paths = sorted(sessions.rglob('telemetry.json'))
    if bulk:
        client = bulk_client(client, paths)
    for path in paths:
        row = read_json(path)
        if row['mode'] != 'live':
            continue
        manifest = read_json(path.with_name('manifest.json'))
        check(manifest['artifact_sha256']['telemetry.json'] == digest(path), 'Telemetry artifact changed')
        observations = fetch_trace(client, row['trace_id'])
        roots = [o for o in observations if o['name'] == 'request' and
                 (o['parent_observation_id'] is None or o.get('is_root_observation') is True)]
        check(len(roots) == 1, 'Expected one request root')
        body = roots[0]['output']
        if isinstance(body, str):
            body = json.loads(body)
        check(sum(o['type'].upper() == 'GENERATION' for o in observations) == body['result']['usage']['llm_calls'],
              'Missing generation observations')
        check(body['telemetry'] == row and body['result'] == read_json(path.with_name('result.json')),
              'Remote trace differs from local result/telemetry')
        native.extend(observations)
        records.append(body['telemetry'])
    check(records, 'No live runs found')
    output.mkdir(parents=True)
    (output / 'live-export.jsonl').write_text(jsonl(records), encoding='utf-8')
    (output / 'langfuse-observations.jsonl').write_text(jsonl(native), encoding='utf-8')
    (output / 'readback.json').write_text(encoded({'runs': len(records), 'observations': len(native),
        'matched': True, 'export_sha256': digest(output / 'live-export.jsonl')}), encoding='utf-8')
    return records


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--sessions', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--bulk', action='store_true', help='fetch the full time-bounded cohort with cursor pagination')
    args = parser.parse_args()
    client = None
    try:
        client = client_from_env()
        rows = readback(client, args.sessions, args.output, bulk=args.bulk)
        print(args.output, len(rows), 'live runs verified against Langfuse')
    except (OSError, ValueError, KeyError, TypeError):
        parser.exit(2, 'Readback failed. Check ingestion, project access and local cohort.\n')
    finally:
        if client:
            client.shutdown()


if __name__ == '__main__':
    main()
