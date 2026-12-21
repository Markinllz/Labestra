"""Bounded parallel research over local and public academic indexes."""
import asyncio
from collections import Counter
from math import log1p
import os
import re
import time

import httpx

from ..kt4.sdk_model import SDKModel
from ..research import keywords
from .catalog import Catalog
from .model import DEFAULT_MODEL, ENDPOINT, Line, Qwen, Stopped
from .report import Chapter, Fact, Report, key, numbers

CODE = re.compile(r'(?<!\w)[A-Z]{2,10}-\d{2,8}(?!\w)')
UNSAFE = re.compile(r'https?://|\[\s*\d|<\w+', re.I)


def contains(text, entity):
    return bool(re.search(r'(?<!\w)' + re.escape(entity) + r'(?!\w)', text, re.I))


def rank(papers, queries):
    words = Counter(w for query in queries for w in keywords(query))
    def score(paper):
        common = keywords(paper.title) & words.keys()
        return sum(words[w] for w in common) + min(4, log1p(max(0, paper.citations)) / 2)
    urls, titles, result = set(), set(), []
    for p in sorted(papers, key=score, reverse=True):
        title = key(p.title)
        if not title or title in titles or p.url in urls or not (p.text or p.arxiv or p.pmc):
            continue
        if not keywords(p.title + ' ' + p.text[:800]).intersection(words):
            continue
        urls.add(p.url)
        titles.add(title)
        result.append(p)
    return result[:75]


def supported(line, facts):
    if not line.text.strip() or UNSAFE.search(line.text) or any(i > len(facts) for i in line.ids):
        return False
    return numbers(line.text) <= numbers(' '.join(facts[i-1].fact for i in line.ids))


def fact_rows(facts):
    return [{'id': i, 'fact': f.fact, 'evidence': f.evidence} for i, f in enumerate(facts, 1)]


class Worker:
    def __init__(self, model, catalog, progress=lambda message: None):
        self.llm = Qwen(model)
        self.catalog = catalog
        self.progress = progress
        self.warnings = set()

    async def preflight(self, codes):
        if not codes:
            return
        if len(codes) > 5:
            raise Stopped('Для одной проверки укажите до пяти кодов терминов.')
        try:
            async with asyncio.timeout(20):
                batches = await asyncio.gather(*(self.catalog.search(c) for c in codes))
        except TimeoutError:
            raise Stopped('Время проверки терминов истекло. Отчёт не составлен.') from None
        for code, papers in zip(codes, batches):
            if not any(contains(p.title + ' ' + p.text, code) for p in papers):
                raise Stopped(f'В доступных источниках не удалось подтвердить термин {code}.')

    async def retrieve(self, topic, context):
        searches = {}
        papers = []
        async def collect(queries):
            fresh = list(dict.fromkeys(q for q in queries if q not in searches))
            batches = await asyncio.gather(*(self.catalog.search(q) for q in fresh))
            for query, rows in zip(fresh, batches):
                searches[query] = list(dict.fromkeys(p.url for p in rows))
                papers.extend(rows)
        await collect(topic.queries)
        anchor = max((p for p in papers if p.s2), key=lambda p: p.citations, default=None)
        if anchor:
            neighbors = await self.catalog.neighbors(anchor)
            if neighbors:
                searches['Цитирование · ' + anchor.title] = [p.url for p in neighbors]
                papers.extend(neighbors)
        initial = rank(papers, topic.queries)
        gaps = await self.llm.ask('gaps', context | {'titles': [p.title[:250] for p in initial[:30]],
                                                     'queries': topic.queries})
        if gaps:
            await collect(gaps.queries)
        candidates = rank(papers, topic.queries + (gaps.queries if gaps else []))
        if len(candidates) > 18 or (len(context['axes']) >= 2 and candidates):
            selection = await self.llm.ask('select', context | {'papers': [
                {'id': i, 'title': p.title[:300], 'citations': p.citations}
                for i, p in enumerate(candidates, 1)]})
            if selection:
                ids = list(dict.fromkeys(i for i in selection.ids if i <= len(candidates)))
                if ids:
                    candidates = [candidates[i-1] for i in ids] + [
                        p for i, p in enumerate(candidates, 1) if i not in ids][:12]
                    return candidates, len(ids), searches
        return candidates[:30], min(18, len(candidates)), searches

    async def extract(self, papers, context):
        texts = await asyncio.gather(*(self.catalog.read(p) for p in papers))
        documents = [{'id': i, 'title': p.title[:300], 'text': text}
                     for i, (p, text) in enumerate(zip(papers, texts), 1) if text]
        if not documents:
            return []
        result = await self.llm.ask('facts', context | {'papers': documents})
        facts, used = [], set()
        for claim in result.facts if result else []:
            i = claim.paper
            quote = ' '.join(claim.quote.split())
            if (i > len(papers) or i in used or len(quote) < 20 or quote not in texts[i-1]
                    or not claim.fact.strip() or UNSAFE.search(claim.fact)
                    or not numbers(claim.fact) <= numbers(quote)):
                self.warnings.add('Часть фактов исключена при сверке цитат и чисел.')
                continue
            facts.append(Fact(papers[i-1], claim.fact, quote, claim.evidence))
            used.add(i)
        if facts and context['ranges']:
            result = await self.llm.ask('filter', context | {'facts': [
                row | {'quote': f.quote} for row, f in zip(fact_rows(facts), facts)]})
            if not result:
                return []
            facts = [f for i, f in enumerate(facts, 1) if i in result.ids]
        statuses = await asyncio.gather(*(self.catalog.available(f.paper) for f in facts))
        if not all(statuses):
            self.warnings.add('Недоступные источники исключены до написания разделов.')
        return [f for f, ok in zip(facts, statuses) if ok]

    async def chapter(self, topic, context, index):
        context = context | {'goal': topic.goal, 'section': topic.title}
        self.progress(f'4 · Раздел {index} · поиск и расширение выборки')
        papers, count, searches = await self.retrieve(topic, context)
        self.progress(f'4 · Раздел {index} · проверка фактов и источников')
        facts = await self.extract(papers[:count], context)
        if not facts and papers[count:]:
            facts = await self.extract(papers[count:], context)
        if not facts:
            self.warnings.add(f'Раздел {index} пропущен. Нет подтверждённых фактов.')
            return None
        section = await self.llm.ask('write', context | {'facts': fact_rows(facts)})
        if section and all(supported(line, facts) for line in section.lines):
            lines = section.lines
        else:
            self.warnings.add(f'Раздел {index} представлен списком фактов.')
            lines = [Line(text=f.fact, ids=[i]) for i, f in enumerate(facts, 1)]
        return Chapter(topic.title, facts, lines, searches)

    async def chapters(self, topics, context):
        slots = asyncio.Semaphore(3)
        async def run_one(i, topic):
            async with slots:
                return await self.chapter(topic, context, i)
        tasks = [asyncio.create_task(run_one(i, topic)) for i, topic in enumerate(topics, 1)]
        try:
            done, pending = await asyncio.wait(tasks, timeout=700, return_when=asyncio.FIRST_EXCEPTION)
            if pending:
                self.warnings.add('Истекло время исследования. Включены только завершённые разделы.')
            completed = [t.result() for t in tasks if t in done]
            return [chapter for chapter in completed if chapter is not None]
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def assemble(self, report, started, codes):
        facts = report.facts
        offset = 0
        for chapter in report.chapters:
            for line in chapter.lines:
                line.ids = [i + offset for i in line.ids]
            offset += len(chapter.facts)
        sources, refs = report.sources()
        evidence = ' '.join(f.paper.title + ' ' + f.quote
                            for i, f in enumerate(facts, 1) if i in refs)
        if any(not contains(evidence, e) for e in codes + report.focus.entities):
            raise Stopped('В выбранных источниках не подтверждены все обязательные имена или коды вопроса.')
        self.progress('6 · Объединение источников')
        self.progress(f'7 · Сборка отчёта · источников {len(sources)}')
        frame = await self.llm.ask('assemble', {'question': report.question,
            'facts': [row for row in fact_rows(facts) if row['id'] in refs]})
        if frame and all(supported(line, facts) and set(line.ids) <= refs.keys()
                         for line in [frame.introduction, frame.conclusion]):
            report.introduction, report.conclusion = frame.introduction, frame.conclusion
        else:
            self.warnings.add('Отчёт собран без введения и вывода.')
        if time.monotonic() - started >= 780:
            self.warnings.add('Сквозная редактура пропущена по времени.')
            return
        self.progress('8 · Сквозная редактура')
        lines, size = [], 0
        for line in report.lines:
            size += len(line.text)
            if size > 20000:
                break
            lines.append(line)
        edited = await self.llm.ask('edit', {'texts': [line.text for line in lines]})
        if edited and len(edited.texts) == len(lines) and all(
            0 < len(text.strip()) <= 900 and not UNSAFE.search(text)
            and numbers(text) == numbers(line.text) for text, line in zip(edited.texts, lines)
        ):
            for text, line in zip(edited.texts, lines):
                line.text = text
        else:
            self.warnings.add('Сохранён исходный текст разделов без сквозной редактуры.')

    async def run(self, question):
        started = time.monotonic()
        question = question.strip()
        if not 1 <= len(question) <= 3000:
            raise Stopped('Нужен вопрос длиной до 3000 символов.')
        self.progress('1 · Проверка терминов')
        codes = list(dict.fromkeys(CODE.findall(question)))
        await self.preflight(codes)
        self.progress('2 · План исследования')
        limit = 4 if len(question.split()) < 4 else 5
        plan = await self.llm.ask('plan', {'question': question, 'max_sections': limit})
        if not plan:
            raise Stopped('Qwen не вернула корректный план. Проверьте модель и соединение.')
        plan.sections = plan.sections[:limit]
        self.progress('3 · Аспекты вопроса и числовые ограничения')
        focus = await self.llm.ask('focus', {'question': question})
        if not focus:
            raise Stopped('Не удалось определить ограничения вопроса.')
        focus.entities = [e for e in focus.entities if contains(question, e)]
        chapters = await self.chapters(plan.sections, {'question': question, **focus.model_dump()})
        if not chapters:
            raise Stopped('Нет разделов с проверяемыми цитатами. Отчёт не составлен. ' +
                          ' '.join(sorted(self.llm.warnings | self.catalog.warnings)))
        self.progress('5 · Проверка сущностей')
        report = Report(question, self.llm.model.model_id, self.catalog.online, plan, focus, chapters)
        await self.assemble(report, started, codes)
        self.progress('9 · Проверка ссылок отчёта и нумерации')
        sources, refs = report.sources()
        facts = report.facts
        if (not sources or set(refs.values()) != set(range(1, len(sources) + 1))
                or not all(supported(line, facts) for line in report.lines)):
            raise Stopped('Не удалось подтвердить ссылки и числа в итоговом отчёте.')
        report.calls = self.llm.calls
        report.warnings = sorted(self.warnings | self.llm.warnings | self.catalog.warnings)
        return report


async def investigate(question, online=True, progress=lambda message: None):
    model = SDKModel(os.getenv('LABESTRA_QWEN_MODEL') or DEFAULT_MODEL, ENDPOINT)
    async with httpx.AsyncClient(timeout=20, headers={'User-Agent': 'Labestra/1.0 (literature research)'}) as client:
        async with Catalog(client, online) as catalog:
            return await Worker(model, catalog, progress).run(question)
