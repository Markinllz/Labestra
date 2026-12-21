"""Portable research notes. Project files never contain credentials or provider payloads."""
from datetime import datetime, timezone
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from .library import library
from .research import Request, insights, research


class Record(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, str_strip_whitespace=True)


class Hypothesis(Record):
    sid: str
    prediction: str = Field(min_length=1, max_length=1200)
    test: str = Field(min_length=1, max_length=1200)
    reject: str = Field(min_length=1, max_length=1200)
    status: Literal['Идея', 'Проверяю', 'Поддержана', 'Отклонена'] = 'Идея'


class Entry(Record):
    time: str = Field(pattern=r'^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d$')
    kind: Literal['Поиск', 'Корпус', 'Гипотеза', 'Наблюдение', 'Решение', 'Задача', 'Ответ']
    text: str = Field(min_length=1, max_length=3500)
    sid: str | None = None
    done: bool = False


class Project(Record):
    version: Literal['labestra-1']
    collection: str
    request: Request
    selected: list[str] = Field(max_length=20)
    ideas: list[Hypothesis] = Field(default_factory=list, max_length=60)
    entries: list[Entry] = Field(default_factory=list, max_length=500)

    def log(self, kind, text, sid=None):
        if len(self.entries) >= 500:
            raise ValueError('Журнал заполнен. Сохраните проект и начните новый поиск.')
        self.entries.append(Entry(time=datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S'),
                                  kind=kind, text=text, sid=sid))

    def export(self):
        return self.model_dump_json(indent=2).encode('utf-8')


def start(review):
    project = Project(version='labestra-1', collection=library().collection_id,
                      request=review.request, selected=review.ids[:5 if review.request.deep else 1])
    for step in review.steps:
        project.log('Поиск', f'{step.name} · {step.query} · {len(step.ids)} работ')
    return project


def restore(blob):
    if len(blob) > 8_000_000:
        raise ValueError('Project too large')
    project = Project.model_validate_json(blob)
    if project.collection != library().collection_id:
        raise ValueError('Collection changed')
    review = research(project.request)
    refs = project.selected + [h.sid for h in project.ideas] + [
        e.sid for e in project.entries if e.sid is not None]
    if (not set(refs) <= set(review.ids) or len(set(project.selected)) != len(project.selected)
            or len({(h.sid, h.prediction) for h in project.ideas}) != len(project.ideas)):
        raise ValueError('Invalid source references')
    return project, review


# Detect a testable factor in the cited passage, then construct an ablation.
# The metrics below are proposed evaluation criteria, never reported measurements.
FACTORS = [
    (r'denoised hard negative', 'очистка сложных отрицательных примеров', 'Recall@20',
     'с одинаковым числом отрицательных примеров до и после фильтрации'),
    (r'cross.?batch negative', 'обмен отрицательными примерами между батчами', 'MRR@10',
     'с обменом примерами между батчами и без него при одном размере батча'),
    (r'augmentation', 'аугментация обучающей выборки', 'доля верных ответов',
     'на исходных и дополненных данных при равном числе шагов'),
    (r'retriev|ranking|passage', 'повторное ранжирование первой сотни документов', 'Recall@10',
     'с повторным ранжированием и без него при одном индексе'),
    (r'faithful|hallucinat|factual|citation', 'проверка каждого утверждения по источнику', 'точность обнаружения фактических ошибок',
     'с проверкой по утверждениям и целиком на одних ответах с ручной разметкой'),
]


def propose(finding, condition=''):
    if not finding.excerpt:
        return []
    sid = finding.source.source_id
    if sid in library().guides:
        g = library().guides[sid]
        variants = [
            (g['condition'], g['metric']),
            (condition.strip() or 'на данных из нового домена', g['metric']),
        ]
        return [Hypothesis(sid=sid,
            prediction=f"Предполагаю, что {condition} вариант «{g['treatment']}» даст более высокое "
                       f"значение метрики «{metric}», чем контроль «{g['control']}».",
            test=f"Сравнить оба варианта {condition}. Зафиксировать бюджет и разбиение, "
                 f"измерить «{metric}» на одних и тех же примерах. Оценить 95%-й доверительный "
                 "интервал парной разности по независимым единицам выборки.",
            reject="Прогноз опровергнут, если верхняя граница интервала для разности с контролем "
                   "не превышает нуля. Если интервал пересекает ноль, вывод пока не определён.")
                for condition, metric in dict.fromkeys(variants)]
    context = ' '.join(q.text for q in (finding.excerpt, finding.result, finding.caveat) if q)
    matches = [rule for rule in FACTORS if re.search(rule[0], ' '.join(context.split()), re.I)]
    if not matches:
        matches = [('', 'отбор обучающих примеров по сложности', 'доля правильных решений',
                    'со случайным отбором и отбором по сложности при одинаковом бюджете разметки')]
    ideas = []
    for _, factor, metric, contrast in matches[:3]:
        sample = finding.datasets[0] if finding.datasets else 'отложенной выборке из задачи статьи'
        scenario = condition.strip() or f'на {sample}'
        ideas.append(Hypothesis(sid=finding.source.source_id,
            prediction=f'Предполагаю, что {scenario} {factor} улучшит показатель «{metric}» относительно контроля.',
            test=f'Сравнить варианты {contrast}. Зафиксировать разбиение, выполнить пять парных запусков '
                 'и посчитать среднюю разность относительно контроля.',
            reject=f'Прогноз опровергнут, если верхняя граница 95%-го интервала для разности по метрике «{metric}» '
                   'не превышает нуля. При пересечении нуля результат неопределён.'))
    return ideas


def bibliography(review, selected):
    records = []
    for i, sid in enumerate(selected, 1):
        source = review.findings[sid].source
        authors = library().authors.get(sid, [])
        fields = {'title': source.title, 'url': source.url, 'year': year(sid)}
        if authors:
            fields.update(author=' and '.join(authors), eprint=source.external_id, archivePrefix='arXiv')
        elif source.external_id and source.external_id.startswith('10.'):
            fields['doi'] = source.external_id
        lines = ['@misc{labestra' + str(i)]
        for k, v in fields.items():
            if v:
                value = re.sub(r'([&%#_])', r'\\\1', v)
                lines.append('  ' + k + ' = {' + value + '}')
        records.append(',\n'.join(lines) + '\n}')
    return '\n\n'.join(records)


def year(sid):
    return '20' + sid[6:8] if sid.startswith('arxiv:') else sid[4:8]


def evidence(f):
    seen = set()
    for label, q in [('По теме', f.excerpt), ('Результат', f.result), ('Ограничение', f.caveat)]:
        if q and q.text not in seen:
            yield label, q
            seen.add(q.text)


def report(project, review):
    def plain(value):
        return re.sub(r'([\\`*_{}\[\]<>#!|])', r'\\\1', ' '.join(value.split()))

    lines = ['# ' + plain(project.request.question), 'Локальная коллекция · ' + project.collection,
             '## Поиск']
    for step in review.steps:
        lines.append(f'{step.name} · {plain(step.query)} · {len(step.ids)} работ')
    lines += ['## Обзор', 'Автоматическая выборка фраз. Числа и смысл выводов требуют проверки.']
    lines.extend(insights(review.findings[s] for s in project.selected))
    for sid in project.selected:
        finding = review.findings[sid]
        lines.append(f'### [{plain(finding.source.title)}]({finding.source.url})')
        if sid in library().authors:
            lines.append('По аннотации · ' + plain(library().guides[sid]['summary']))
            lines.append(plain(', '.join(library().authors[sid])) + ' · [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/) · текст извлечён из PDF')
        for label, quote in evidence(finding):
            lines.extend([f'**{label}** · {library().location(quote.fragment)} · `{quote.fragment.fragment_id}`',
                          '> ' + plain(quote.text)])
    lines.append('## Гипотезы · оценки автора журнала')
    for h in project.ideas:
        lines.extend([f'**{h.status}** · [{h.sid}]({library().sources[h.sid].url})',
                      plain(h.prediction), plain(h.test), plain(h.reject)])
    lines.append('## Журнал лаборанта · UTC')
    for entry in project.entries:
        status = '✓ ' if entry.done else ''
        lines.append(f'{entry.time} · {entry.kind} · {entry.sid or ""} {status}{plain(entry.text)}')
    return '\n\n'.join(lines)
