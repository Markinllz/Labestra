"""Reproducible, offline literature review over the web collection."""
from collections import Counter
from dataclasses import dataclass
from functools import lru_cache
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from .baseline import terms
from .library import library
from .schemas import Fragment, Source


class Request(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True, strict=True)
    question: str = Field(min_length=1, max_length=10000)
    query: str = Field(min_length=1, max_length=1000)
    deep: bool
    scope: Literal['all', 'acl', 'arxiv'] = 'all'


@dataclass(frozen=True)
class Step:
    name: str
    query: str
    ids: list[str]


@dataclass(frozen=True)
class Quote:
    text: str
    fragment: Fragment


@dataclass(frozen=True)
class Finding:
    source: Source
    excerpt: Quote | None
    result: Quote | None
    caveat: Quote | None
    metrics: list[str]
    datasets: list[str]


@dataclass(frozen=True)
class Review:
    request: Request
    steps: list[Step]
    findings: dict[str, Finding]

    @property
    def ids(self):
        return list(self.findings)


STOP = set('the this these those their with from that have using into learning models model '
           'based towards through what which does how when and for are can via its technical '
           'contributions study our paper new approach method methods'.split())
RESULT = re.compile(r'\b(outperform\w*|improv\w*|achiev\w*|exceed\w*|surpass\w*|results? (show|demonstrate)|reduce[sd]?)\b', re.I)
CAVEAT = re.compile(r'\b(limitation[s]?|suffers?|struggles?|fails?|failure[s]?|shortcoming[s]?|'
                    r'limited (?:by|to)|remains? (?:a )?challeng\w*|degrades?|drawback[s]?)\b', re.I)
METRICS = ('mIoU', 'IoU', 'Dice', 'mAP', 'AP50', 'F1', 'accuracy', 'precision', 'recall',
           'MRR', 'NDCG', 'BLEU', 'ROUGE', 'PSNR', 'SSIM', 'LPIPS', 'FID', 'CLIPScore',
           'FVD', 'EPE', 'MPJPE', 'FPS', 'latency', 'FLOPs', 'J&F', 'exact match')
DATASETS = ('ImageNet', 'COCO', 'DAVIS', 'YouTube-VOS', 'SA-V', 'MOSE', 'ADE20K', 'KITTI',
            'Cityscapes', 'Pascal VOC', 'ScanNet', 'CIFAR-10', 'CIFAR-100', 'UCF101', 'VBench',
            'Human3.6M', 'MS MARCO', 'MSMARCO', 'Natural Questions', 'TriviaQA', 'SQuAD',
            'Waymo', 'nuScenes', 'CUB-200-2011', 'ILSVRC', 'T2I-CompBench', 'PIE-Bench',
            'ColorFlow-Bench', 'MOT17', 'MOT20', 'ViLG-300', 'ParaPrompts', 'Nr3D', 'Sr3D',
            'ScanRefer', 'NExT-QA', 'EgoSchema', 'SVT', 'IIIT5K', 'CP-Bench', 'POPE',
            'HotpotQA', 'FEVER', 'KILT', 'BEIR', 'WebQuestions', 'CNN/DailyMail')


def mentions(text, names):
    return [name for name in names if re.search(r'(?<!\w)' + re.escape(name) + r'(?!\w)', text, re.I)]


def keywords(text):
    return {w for w in terms(text) if len(w) > 1 and w not in STOP}


def expansion(hits, seed):
    # Pseudo-relevance feedback from titles avoids using any held-out labels.
    common = Counter()
    for source in hits[:4]:
        common.update(sorted(w for w in keywords(source.title) - seed if len(w) > 2))
    return [word for word, _ in common.most_common(4)]


def steps_for(req, raw):
    def search(query):
        return raw.search_sources(query, {}, library().collection_id)

    seed = keywords(req.query)
    initial = ' '.join(dict.fromkeys(w for w in terms(req.query) if w in seed))
    hits = search(initial if req.deep and initial else req.query)
    if req.deep:
        # Rerank BM25 candidates using title overlap and the user's Russian question.
        focus = {word[:5] for word in keywords(req.question) if len(word) > 4}
        def relevance(source):
            guide = library().guides.get(source.source_id, {})
            description = guide.get('summary', '') + ' ' + guide.get('topic', '')
            match = {word[:5] for word in keywords(description)} & focus
            return 2 * len(keywords(source.title) & seed) + min(3, len(match))
        hits.sort(key=relevance, reverse=True)
        top = library().guides.get(hits[0].source_id) if hits else None
        if top:
            # Prefer related tasks over incidental matches in long paper bodies.
            def same_topic(source):
                return library().guides.get(source.source_id, {}).get('topic') == top['topic']
            hits.sort(key=lambda s: relevance(s) + 4 * same_topic(s), reverse=True)
            first_hit = hits[0]
            hits = [s for s in hits if s == first_hit or same_topic(s) or relevance(s) >= 2]
    first = Step('Поиск', initial if req.deep and initial else req.query,
                 [s.source_id for s in hits[:6 if req.deep else 20]])
    if not req.deep or not hits:
        return [first]
    extra = expansion(hits, seed)
    anchor = sorted(seed, key=lambda w: (w not in keywords(hits[0].title), -len(w), w))[:3]
    steps = [first]
    for label, words in [('Связанные методы', extra),
                         ('Проверка ограничений', ['limitations', 'failure', 'evaluation'])]:
        if not words:
            continue
        query = ' '.join(anchor + words)[:1000]
        related = []
        for source in search(query):
            titles = keywords(source.title)
            # Do not let generic follow-up words alone pull in unrelated papers.
            if label == 'Проверка ограничений' and not any(row[3] for row in sentences(source.source_id)):
                continue
            if source in hits[:6] or titles & seed or len(titles.intersection(extra)) >= 2:
                related.append(source.source_id)
            if len(related) == 5:
                break
        steps.append(Step(label, query, related))
    return steps


@lru_cache(maxsize=70)
def sentences(sid):
    rows, seen = [], set()
    for fragment in library().passages.get(sid, []):
        for match in re.finditer(r'\S[\s\S]*?[.!?](?=\s|$)', fragment.text):
            text = match.group()
            normalized = ' '.join(text.split())
            if not 42 <= len(normalized) <= 550 or normalized in seen or '@' in text:
                continue
            if match.start() == 0 and not fragment.location.startswith('chars:0:'):
                continue
            if len(re.findall('[a-zA-Z]', text)) < len(text) * .48:
                continue
            seen.add(normalized)
            rows.append((Quote(text, fragment), keywords(text), bool(RESULT.search(normalized)),
                         bool(CAVEAT.search(normalized))))
    return rows


def analyze(source, seed):
    rows = sentences(source.source_id)
    title = keywords(source.title)
    def best(index=None):
        candidates = []
        for rank, row in enumerate(rows):
            quote, words, result, _ = row
            overlap = len(words & seed)
            if index and not row[index]:
                continue
            if not overlap and not words.intersection(title):
                continue
            score = 4 * overlap + min(2, len(words & title)) + 3 / (1 + rank / 15)
            if index is None:
                score += 4 * bool(re.search(r'\b(we (?:propose|introduce|present|make)|namely)\b', quote.text, re.I))
                score += 3 * len(words.intersection({'namely', 'strategies', 'contributions'}))
            if index == 2:
                score += 4 * bool(re.search(r'\d(?:\.\d+)?%', quote.text))
                score += 2 * bool(mentions(quote.text, METRICS + DATASETS))
            candidates.append((score, quote))
        return max(candidates, key=lambda pair: pair[0], default=(0, None))[1]

    excerpt, result, caveat = best(), best(2), best(3)
    # Measure mentions only in the displayed evidence, not the bibliography.
    text = ' '.join(q.text for q in (excerpt, result, caveat) if q)
    return Finding(source, excerpt, result, caveat, mentions(text, METRICS), mentions(text, DATASETS))


def research(request):
    query = request.query
    if not 1 <= len(terms(query)) <= 100:
        raise ValueError('Введите от 1 до 100 слов для поиска.')
    data = library()
    raw = data.index({'top_k': 20}, request.scope)
    try:
        steps = steps_for(request, raw)
    finally:
        raw.close()
    ids = list(dict.fromkeys(sid for step in steps for sid in step.ids))
    seed = keywords(query)
    findings = {sid: analyze(data.sources[sid], seed) for sid in ids}
    # A mention in the references alone is insufficient for the limitation branch.
    steps = [Step(step.name, step.query, [sid for sid in step.ids if findings[sid].caveat])
             if step.name == 'Проверка ограничений' else step for step in steps]
    included = {sid for step in steps for sid in step.ids}
    return Review(request, steps, {sid: f for sid, f in findings.items() if sid in included})


def insights(findings):
    """Counts concern selected evidence only. They never imply agreement or quality."""
    rows = list(findings)
    if not rows:
        return []
    results = sum(bool(f.result) for f in rows)
    cautions = sum(bool(f.caveat) for f in rows)
    lines = [f'В {results} из {len(rows)} работ найдены фразы о результатах, '
             f'в {cautions} — о возможных ограничениях.']
    themes = Counter(library().guides[f.source.source_id]['topic'] for f in rows
                     if f.source.source_id in library().guides)
    if themes:
        lines.insert(0, 'Темы CV · ' + ', '.join(f'{name} ({n})' for name, n in themes.most_common()))
    for field, label in [('metrics', 'Метрики'), ('datasets', 'Наборы данных')]:
        counts = Counter(name for f in rows for name in getattr(f, field))
        if counts:
            lines.append(label + ' в выдержках · ' + ', '.join(f'{n} ({k})' for n, k in counts.most_common(5)))
    pairs = Counter((d, m) for f in rows for d in f.datasets for m in f.metrics)
    repeated = [f'{d} / {m}' for (d, m), n in pairs.most_common() if n > 1]
    if repeated:
        lines.append('Совпали упоминания набора и метрики · ' + ', '.join(repeated[:3]) +
                     '. Перед сравнением проверьте разбиение и протокол.')
    elif len(rows) > 1:
        lines.append('В выдержках нет общей пары «набор данных + метрика» для двух работ. '
                     'Сравнение чисел потребует проверки полных текстов.')
    if not cautions:
        lines.append('Ограничения не выделены автоматически. Проверьте разделы Discussion и Limitations вручную.')
    return lines
