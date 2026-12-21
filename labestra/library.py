"""Immutable local web collection. Frozen CLI datasets keep their original index."""
from collections import defaultdict
from dataclasses import dataclass
from functools import lru_cache
from hashlib import sha256
import json

from .data import load_fragments, load_sources, validate_dataset
from .runner import ROOT
from .schemas import Fragment, Source
from .search import LocalSearch


@dataclass(frozen=True)
class Library:
    collection_id: str
    sources: dict[str, Source]
    passages: dict[str, list[Fragment]]
    pages: dict[str, int]
    authors: dict[str, list[str]]
    guides: dict[str, dict[str, str]]

    def index(self, config, scope='all'):
        # SQLite connections belong to one thread. Cache only the input records.
        sources = [s for s in self.sources.values()
                   if scope == 'all' or s.source_id.startswith(scope + ':')]
        return LocalSearch(sources=sources,
                           fragments=[f for s in sources for f in self.passages.get(s.source_id, [])],
                           collection_id=self.collection_id, config=config)

    def location(self, fragment):
        page = self.pages.get(fragment.fragment_id)
        return (f'с. {page} · ' if page else '') + fragment.location


def spans(text, size=1800):
    start = 0
    while start < len(text):
        end = start + size
        if end >= len(text):
            yield start, len(text)
            break
        boundary = text.rfind('. ', start + size // 2, end)
        end = boundary + 1 if boundary >= 0 else end
        yield start, end
        start = end - 220


@lru_cache(maxsize=1)
def library():
    validate_dataset(ROOT)
    data = ROOT / 'data'
    sources = {s.source_id: s for s in load_sources(data / 'sources.jsonl')}
    passages = defaultdict(list)
    for f in load_fragments(data / 'fragments.jsonl'):
        passages[f.source_id].append(f)
    pages, authors, guides = {}, {}, {}
    fingerprint = sha256((data / 'manifest.json').read_bytes())
    for path in sorted((data / 'vision').glob('*.json')):
        blob = path.read_bytes()
        fingerprint.update(blob)
        paper = json.loads(blob)
        sid = 'arxiv:' + paper['id'] + 'v' + str(paper['version'])
        text = '\n'.join(paper['pages'])
        digest = sha256(text.encode()).hexdigest()
        if sid in sources or not text.strip() or path.stem != paper['id']:
            raise ValueError('Invalid vision record')
        sources[sid] = Source(sid, paper['title'], 'arXiv · cs.CV', 'full_text', sid[6:],
                              'https://arxiv.org/abs/' + sid[6:], str(path.relative_to(ROOT)), digest)
        authors[sid] = paper['authors']
        guides[sid] = paper['guide']
        offset = 0
        for page, content in enumerate(paper['pages'], 1):
            for start, end in spans(content):
                loc = f'chars:{offset + start}:{offset + end}'
                fid = sha256(f'{sid}:{digest}:{loc}'.encode()).hexdigest()
                passages[sid].append(Fragment(fid, sid, content[start:end], loc, digest))
                pages[fid] = page
            offset += len(content) + 1
    return Library('web-' + fingerprint.hexdigest()[:16], sources, dict(passages), pages, authors, guides)
