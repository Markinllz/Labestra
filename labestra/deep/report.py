"""Assemble text with citations assigned by the program, never copied from the LLM."""
from dataclasses import dataclass, field
import re

from .catalog import Paper
from .model import Line, Plan, Focus


def key(title):
    return ' '.join(re.findall(r'\w+', title.casefold()))


def numbers(text):
    return set(re.findall(r'\d+(?:\.\d+)?', text.replace(',', '.')))


def plain(text):
    # Both downloaded Markdown and the web page display untrusted model/source text.
    text = ' '.join(text.split())
    return re.sub(r'([\\`*_{}\[\]<>#|!])', r'\\\1', text)


@dataclass
class Fact:
    paper: Paper
    fact: str
    quote: str
    evidence: str


@dataclass
class Chapter:
    title: str
    facts: list[Fact]
    lines: list[Line]
    searches: dict[str, list[str]]


@dataclass
class Report:
    question: str
    model: str
    online: bool
    plan: Plan
    focus: Focus
    chapters: list[Chapter]
    introduction: Line | None = None
    conclusion: Line | None = None
    warnings: list[str] = field(default_factory=list)
    calls: int = 0

    @property
    def facts(self):
        return [fact for chapter in self.chapters for fact in chapter.facts]

    @property
    def lines(self):
        return ([self.introduction] if self.introduction else []) + [
            line for chapter in self.chapters for line in chapter.lines
        ] + ([self.conclusion] if self.conclusion else [])

    def sources(self):
        facts = self.facts
        urls, titles, sources, refs = {}, {}, [], {}
        for line in self.lines:
            for i in line.ids:
                paper = facts[i-1].paper
                title = key(paper.title)
                number = urls.get(paper.url) or titles.get(title)
                if not number:
                    sources.append(paper)
                    number = len(sources)
                refs[i] = urls[paper.url] = titles[title] = number
        return sources, refs

    def markdown(self):
        sources, refs = self.sources()
        def paragraph(line):
            citations = ' '.join(f'[{n}]' for n in dict.fromkeys(refs[i] for i in line.ids))
            return plain(line.text) + ' ' + citations
        parts = ['# ' + plain(self.plan.title), plain(self.question)]
        if self.introduction:
            parts.append(paragraph(self.introduction))
        for chapter in self.chapters:
            parts.append('## ' + plain(chapter.title))
            parts.extend(map(paragraph, chapter.lines))
        if self.conclusion:
            parts.extend(['## Вывод', paragraph(self.conclusion)])
        parts.append('## Источники')
        parts.extend(f'[{i}] {plain(p.title)} · <{p.url}>' for i, p in enumerate(sources, 1))
        parts.append('## Основания')
        parts.extend(f'[{refs[i]}] {f.evidence} · «{plain(f.quote)}»'
                     for i, f in enumerate(self.facts, 1) if i in refs)
        parts.append(f'Модель {self.model} · обращений {self.calls}. Проверьте выводы по первоисточникам.')
        parts.extend(self.warnings)
        return '\n\n'.join(parts) + '\n'
