"""Interactive corpus selection and bounded J2 execution over public data."""

import asyncio
from dataclasses import asdict
import hashlib
import io
import json
import math
import os
import shlex
import sys
from threading import Lock
import uuid
import zipfile

from .data import load_cases
from .library import library
from .runner import ROOT, encoded
from .schemas import Case, Corpus, Limits
from .kt4.contracts import RunMetadata
from .kt4.runner import run_one
from .kt4.sdk_model import SDKModel


def configuration():
    return json.loads((ROOT / 'configs/demo.json').read_text(encoding='utf-8'))


def open_data():
    data = library()
    cases = load_cases(ROOT / 'eval/dev/tasks.jsonl')
    return (data.index(configuration()['search']), {}, cases, list(data.sources.values()),
            {'collection_id': data.collection_id}, [])


def selected_corpus(source_ids, sources, collection_id):
    known = {s.source_id for s in sources}
    if not source_ids or len(source_ids) > 20 or len(set(source_ids)) != len(source_ids):
        raise ValueError('Выберите от 1 до 20 разных источников.')
    if not set(source_ids) <= known:
        raise ValueError('Источник отсутствует в коллекции.')
    key = hashlib.sha256(encoded(sorted(source_ids)).encode()).hexdigest()[:20]
    return Corpus('demo-' + key, collection_id, list(source_ids))


class LiveBudget:
    """Process-wide reservations; unknown charges halt subsequent requests."""
    def __init__(self, limit=.50):
        self.limit, self.spent, self.reserved = limit, 0., 0.
        self.unknown = False
        self.lock = Lock()

    def reserve(self, amount):
        with self.lock:
            if self.unknown or self.spent + self.reserved + amount > self.limit + 1e-12:
                raise ValueError('Лимит демонстрации исчерпан или расход предыдущего вызова неизвестен.')
            self.reserved += amount

    def settle(self, reservation, cost):
        with self.lock:
            self.reserved -= reservation
            if cost is None or not math.isfinite(cost) or cost < 0 or cost > reservation + 1e-12:
                self.unknown = True
            else:
                self.spent += cost


def execute(question, query, source_ids, *, live=False, client=None, budget=None):
    question, query = question.strip(), query.strip()
    if not question or len(question) > 10000 or not query or len(query) > 2000:
        raise ValueError('Введите вопрос (до 10 000 символов) и английский запрос (до 2 000).')
    config = configuration()
    raw, _, _, sources, manifest, warnings = open_data()
    try:
        corpus = selected_corpus(source_ids, sources, manifest['collection_id'])
        if live and (client is None or budget is None):
            raise ValueError('Для live-ответа нужны трассировка и лимит расходов.')
        case = Case('demo-question', 'J2', 'dev', 'interactive', 'demo', question,
                    corpus.collection_id, query, corpus.corpus_revision_id,
                    limits=Limits(**config['limits']))
        rid = 'demo-' + uuid.uuid4().hex
        meta = RunMetadata(rid, rid, case.case_id, 'system' if live else 'baseline',
                           'dev', 1, 'live' if live else 'fixture')
        reservation = config['limits']['max_cost']
        if live:
            budget.reserve(reservation)
        cost = None
        try:
            result, row, payload = asyncio.run(run_one(case, config, meta, raw,
                {corpus.corpus_revision_id: corpus},
                model=SDKModel(config['model']['model_id'], config['model']['base_url']) if live else None,
                client=client if live else None, experiment_id='defense-demo'))
            cost = result.usage.cost
        finally:
            if live:
                budget.settle(reservation, cost)
        evidence_ids = {e.fragment_id for c in result.claims for e in c.evidence}
        fragments = {f.fragment_id: asdict(f) for sid in source_ids
                     for f in library().passages.get(sid, []) if f.fragment_id in evidence_ids}
        payload['evidence.json'] = encoded({fid: fragments[fid] for fid in evidence_ids})
        payload['sources.json'] = encoded({s.source_id: asdict(s) for s in sources if s.source_id in source_ids})
        payload['demo.json'] = encoded({'purpose': 'interactive demonstration; not the frozen KT4 experiment',
            'warnings': warnings, 'corpus': asdict(corpus), 'model_id': config['model']['model_id'] if live else None})
        payload['manifest.json'] = encoded({'artifact_sha256': {
            name: hashlib.sha256(text.encode()).hexdigest() for name, text in payload.items()}})
        return {'result': asdict(result), 'telemetry': row, 'payload': payload,
                'evidence': {fid: fragments[fid] for fid in evidence_ids},
                'sources': {s.source_id: asdict(s) for s in sources if s.source_id in source_ids},
                'saved': False}
    finally:
        raw.close()


def bundle(record):
    out = io.BytesIO()
    with zipfile.ZipFile(out, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
        for name, text in record['payload'].items():
            archive.writestr(name, text)
    return out.getvalue()


def saved_example():
    return json.loads((ROOT / 'data/demo-example.json').read_text(encoding='utf-8'))


def launch():
    """Load only server settings from the local .env, without shell expansion."""
    allowed = {'LABESTRA_API_KEY', 'LANGFUSE_BASE_URL', 'LANGFUSE_PUBLIC_KEY',
               'LANGFUSE_SECRET_KEY', 'LABESTRA_DEMO_ACCESS_CODE', 'LABESTRA_QWEN_MODEL', 'LABESTRA_S2_KEY'}
    env = ROOT / '.env'
    if env.is_file():
        for line in env.read_text(encoding='utf-8').splitlines():
            line = line.strip().removeprefix('export ')
            if not line or line.startswith('#') or '=' not in line:
                continue
            name, value = line.split('=', 1)
            if name.strip() not in allowed:
                continue
            parts = shlex.split(value, comments=True)
            if len(parts) == 1:
                os.environ.setdefault(name.strip(), parts[0])
    from streamlit.web import cli
    sys.argv = ['streamlit', 'run', str(ROOT / 'web/app.py'), *sys.argv[1:]]
    cli.main()


if __name__ == '__main__':
    launch()
