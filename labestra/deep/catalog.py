"""Per-run academic search. Only provider IDs, never model-supplied URLs, reach HTTP."""
import asyncio
from collections import defaultdict
from dataclasses import dataclass
from html import unescape
import json
import os
import re
from urllib.parse import quote, urlsplit
from xml.etree import ElementTree

import httpx

from ..library import library
from ..schemas import ToolFailure
from ..search import _source_text

S2 = 'https://api.semanticscholar.org/graph/v1/paper'
PMC = 'https://www.ebi.ac.uk/europepmc/webservices/rest'
FIELDS = 'title,abstract,citationCount,externalIds'
ARXIV = r'\d{4}\.\d{4,5}(?:v\d+)?'
HOSTS = {'arxiv.org', 'doi.org', 'aclanthology.org', 'www.semanticscholar.org', 'europepmc.org'}
ERRORS = (httpx.HTTPError, TimeoutError, ValueError, KeyError, AttributeError,
          TypeError, IndexError, ElementTree.ParseError, ToolFailure)


def clean(text):
    return ' '.join(unescape(re.sub(r'<[^>]{1,1000}>', ' ', text or '')).split())


@dataclass(frozen=True)
class Paper:
    title: str
    url: str
    text: str
    origin: str
    citations: int = 0
    s2: str = ''
    pmc: str = ''
    arxiv: str = ''


def doi_url(doi):
    if re.fullmatch(r'10\.\d{4,9}/\S+', doi or '', re.I):
        return 'https://doi.org/' + quote(doi.lower(), safe='/')
    return ''


def semantic(row):
    sid = row.get('paperId') or ''
    if not re.fullmatch('[a-fA-F0-9]{40}', sid):
        return None
    ids = row.get('externalIds') or {}
    arxiv = ids.get('ArXiv') or ''
    url = doi_url(ids.get('DOI')) or 'https://www.semanticscholar.org/paper/' + sid
    if re.fullmatch(ARXIV, arxiv):
        url = 'https://arxiv.org/abs/' + arxiv
    return Paper(clean(row.get('title')), url, clean(row.get('abstract')), 'Semantic Scholar',
                 int(row.get('citationCount') or 0), sid, arxiv=arxiv)


class Catalog:
    def __init__(self, client, online=True):
        self.client = client
        self.online = online
        self.providers = {'Labestra': self.local}
        if online:
            self.providers.update({'Semantic Scholar': self.semantic_search, 'Crossref': self.crossref,
                                   'Europe PMC': self.europe, 'arXiv': self.arxiv_search})
        self.index = None
        self.cache = {}
        self.locks = defaultdict(asyncio.Lock)
        self.next_request = defaultdict(float)
        self.warnings = set()
        self.paused = set()
        self.connections = asyncio.Semaphore(8)

    async def __aenter__(self):
        self.index = library().index({'top_k': 8})
        return self

    async def __aexit__(self, *_):
        self.index.close()

    async def fetch(self, url, **params):
        host = urlsplit(url).hostname
        async with self.locks[host]:
            loop = asyncio.get_running_loop()
            await asyncio.sleep(max(0, self.next_request[host] - loop.time()))
            if host in self.paused:
                raise ValueError('rate limited')
            delay = {'export.arxiv.org': 3.1, 'api.semanticscholar.org': 1.1}.get(host, .25)
            self.next_request[host] = loop.time() + delay
        headers = {}
        if host == 'api.semanticscholar.org' and os.getenv('LABESTRA_S2_KEY'):
            headers['x-api-key'] = os.environ['LABESTRA_S2_KEY']
        async with self.connections, self.client.stream('GET', url, params=params, headers=headers) as response:
            if response.status_code == 429:
                self.paused.add(host)
                self.warnings.add(f'{host} · лимит запросов, дальнейший поиск в этой базе отключён')
            response.raise_for_status()
            body = bytearray()
            async for chunk in response.aiter_bytes():
                body.extend(chunk)
                if len(body) > 5_000_000:
                    raise ValueError('oversize')
            return body.decode('utf-8', errors='replace')

    async def local(self, query):
        data = library()
        rows = self.index.search_sources(query, {}, data.collection_id)
        return [Paper(s.title, s.url, _source_text(data.passages.get(s.source_id, [])[:3]),
                      'Labestra') for s in rows if s.url]

    async def semantic_search(self, query):
        raw = await self.fetch(S2 + '/search', query=query, fields=FIELDS, limit=8)
        return [semantic(row) for row in json.loads(raw)['data']]

    async def crossref(self, query):
        raw = await self.fetch('https://api.crossref.org/works', **{
            'query.title': query, 'rows': 8,
            'filter': 'type:journal-article,type:proceedings-article,has-abstract:true',
        })
        return [Paper(clean(row['title'][0]), doi_url(row.get('DOI')), clean(row.get('abstract')),
                      'Crossref', int(row.get('is-referenced-by-count') or 0))
                for row in json.loads(raw)['message']['items'] if row.get('title')
                and row.get('type') in ('journal-article', 'proceedings-article', 'posted-content')]

    async def europe(self, query):
        raw = await self.fetch(PMC + '/search', query=query, resultType='core', format='json', pageSize=8)
        papers = []
        for row in json.loads(raw)['resultList']['result']:
            pmc = row.get('pmcid', '')
            url = doi_url(row.get('doi'))
            if re.fullmatch(r'PMC\d+', pmc):
                url = 'https://europepmc.org/articles/' + pmc
            papers.append(Paper(clean(row.get('title')), url, clean(row.get('abstract')), 'Europe PMC',
                                int(row.get('citedByCount') or 0), pmc=pmc if row.get('isOpenAccess') == 'Y' else ''))
        return papers

    async def arxiv_search(self, query):
        words = re.findall(r'[\w-]+', query)
        raw = await self.fetch('https://export.arxiv.org/api/query',
                               search_query=' AND '.join('all:' + word for word in words), max_results=8)
        if '<!DOCTYPE' in raw or '<!ENTITY' in raw:
            raise ValueError('unexpected XML')
        papers = []
        for entry in ElementTree.fromstring(raw).findall('{*}entry'):
            sid = entry.findtext('{*}id', '').split('/')[-1]
            if re.fullmatch(ARXIV, sid):
                papers.append(Paper(clean(entry.findtext('{*}title')), 'https://arxiv.org/abs/' + sid,
                                    clean(entry.findtext('{*}summary')), 'arXiv', arxiv=sid))
        return papers

    async def search(self, query):
        async def one(name, provider):
            key = (name, query.strip().casefold())
            async with self.locks[key]:
                if key not in self.cache:
                    try:
                        async with asyncio.timeout(60):
                            rows = await provider(query)
                        self.cache[key] = [p for p in rows if p and p.url and p.title][:8]
                    except ERRORS:
                        self.warnings.add(f'{name} · часть запросов не выполнена')
                        return []
                return self.cache[key]
        batches = await asyncio.gather(*(one(*item) for item in self.providers.items()))
        return [p for batch in batches for p in batch]

    async def neighbors(self, paper):
        if not self.online or not paper.s2:
            return []
        async def edge(kind, field):
            try:
                async with asyncio.timeout(30):
                    raw = await self.fetch(f'{S2}/{paper.s2}/{kind}', fields=FIELDS, limit=8)
                rows = (semantic(r[field]) for r in json.loads(raw)['data'] if r.get(field))
                return [p for p in rows if p and p.title]
            except ERRORS:
                self.warnings.add('Semantic Scholar · граф цитирования неполный')
                return []
        refs, cites = await asyncio.gather(edge('references', 'citedPaper'), edge('citations', 'citingPaper'))
        return refs + cites

    async def read(self, paper):
        """Prefer available full text. Keep the abstract on failure or timeout."""
        if self.online:
            try:
                async with asyncio.timeout(12):
                    if re.fullmatch('PMC[0-9]+', paper.pmc):
                        raw = await self.fetch(f'{PMC}/{paper.pmc}/fullTextXML')
                    elif re.fullmatch(ARXIV, paper.arxiv):
                        raw = await self.fetch('https://arxiv.org/html/' + paper.arxiv)
                    else:
                        return ' '.join(paper.text.split())[:2000]
                    body = re.search(r'<(?:body|article)\b[^>]*>(.*)', raw, re.S | re.I)
                    if body:
                        text = clean(re.sub(r'<(script|style)\b.*?</\1>', ' ', body[1], flags=re.S | re.I))
                        if len(text) >= 500:
                            return text[:2000]
            except ERRORS:
                self.warnings.add('Для части работ полный текст недоступен. Использованы доступные аннотации.')
        return ' '.join(paper.text.split())[:2000]

    async def available(self, paper):
        url = urlsplit(paper.url)
        if url.scheme != 'https' or url.netloc not in HOSTS:
            return False
        if not self.online:
            return paper.origin == 'Labestra'
        try:
            async with asyncio.timeout(15), self.connections:
                async with self.client.stream('GET', paper.url, follow_redirects=False) as response:
                    # DOI targets can be arbitrary publisher hosts. Never fetch a redirect.
                    if response.is_redirect:
                        return urlsplit(response.headers.get('location', '')).scheme == 'https'
                    return response.is_success
        except ERRORS:
            return False
