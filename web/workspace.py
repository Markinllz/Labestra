"""Streamlit views for a single local study."""
from dataclasses import asdict
from pathlib import Path

import streamlit as st

from labestra.library import library
from labestra.notebook import bibliography, evidence, propose, report, year
from labestra.research import insights

HERE = Path(__file__).parent
AVAILABILITY = {'full_text': 'Полный текст', 'abstract': 'Аннотация', 'metadata': 'Метаданные'}
GRAPH = st.components.v2.component('labestra_search_graph',
    html='<div class="map"></div><div class="info" aria-live="polite"></div>',
    js=(HERE / 'graph.js').read_text(), css=(HERE / 'graph.css').read_text())


def title(sid):
    return library().sources[sid].title


def stats(items):
    st.html('<div class="statline">' + ''.join(
        f'<div><b>{number}</b>{caption}</div>' for number, caption in items) + '</div>')


def source_view(finding, key):
    s = finding.source
    st.caption(f'{s.origin} · {year(s.source_id)} · {AVAILABILITY[s.availability]} · {s.source_id}')
    if s.source_id in library().guides:
        guide = library().guides[s.source_id]
        st.write(guide['summary'])
        st.caption(', '.join(library().authors[s.source_id]) +
                   ' · [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/) · текст извлечён из PDF')
    if not finding.excerpt:
        st.info('Не удалось выделить подходящую цитату.')
    for label, q in evidence(finding):
        st.markdown(f'**{label}**')
        st.text(q.text)
        st.caption(library().location(q.fragment) + ' · ' + q.fragment.fragment_id)
    if s.url:
        st.link_button('Открыть публикацию ↗', s.url, key=key + s.source_id)


def overview(project, review):
    rows = [review.findings[sid] for sid in project.selected]
    if not rows:
        st.info('Выберите статьи для обзора.')
        return
    stats([(len(review.steps), 'запросов'), (len(review.ids), 'найдено работ'),
           (len(rows), 'в корпусе'), (sum(f.source.availability == 'full_text' for f in rows), 'полных текстов')])
    if review.request.deep:
        st.subheader('Краткий обзор')
        for i, row in enumerate(rows, 1):
            guide = library().guides.get(row.source.source_id)
            if guide:
                st.markdown(f"**[{i}] {row.source.title.split(':')[0]}** · {guide['summary']}")
            elif row.excerpt:
                st.markdown(f'**[{i}] {row.source.title}**')
                st.text(row.excerpt.text)
        st.caption('Русские описания составлены по аннотациям CV. Английские выдержки приведены дословно.')
    st.subheader('Что удалось сопоставить')
    for line in insights(rows):
        st.write(line)
    st.caption('Поиск по словам и маркерам в тексте. Фраза об ограничении может касаться другого метода. '
               'Проверьте контекст перед выводами.')
    with st.expander('Ход поиска'):
        for step in review.steps:
            st.write(f'{step.name} · {len(step.ids)}')
            st.text(step.query)
    st.subheader('Источники и основания')
    for i, finding in enumerate(rows, 1):
        with st.expander(f'{i}. {finding.source.title}', expanded=i == 1):
            source_view(finding, 'overview')


def compare(project, review):
    st.subheader('Сравнение работ')
    if not project.selected:
        st.info('Добавьте работы в корпус.')
        return
    rows = [review.findings[sid] for sid in project.selected]
    st.caption('В таблице указаны упоминания в выбранных фрагментах. Прочерк означает, что совпадение не найдено.')
    st.dataframe([{'Статья': f.source.title, 'Год': year(f.source.source_id),
                   'Метрики': ', '.join(f.metrics) or '—', 'Данные': ', '.join(f.datasets) or '—',
                   'Результат': f.result.text if f.result else '—',
                   'Ограничение': f.caveat.text if f.caveat else '—'} for f in rows],
                 hide_index=True, width='stretch')
    if len(rows) > 1:
        left, right = st.columns(2)
        with left:
            a = st.selectbox('Первая работа', project.selected, format_func=title)
        with right:
            b = st.selectbox('Вторая работа', [s for s in project.selected if s != a], format_func=title)
        for column, sid in zip((left, right), (a, b)):
            with column:
                source_view(review.findings[sid], 'compare')
    else:
        st.info('Добавьте ещё одну работу, чтобы посмотреть цитаты рядом.')


def graph(project, review):
    st.subheader('Граф поиска')
    st.caption('Выберите запрос или статью, чтобы подсветить связи. Линии показывают попадание в выдачу. '
               'Галочкой отмечен выбранный корпус.')
    papers = [{'id': sid, 'chosen': sid in project.selected, 'title': f.source.title,
               'url': f.source.url, 'quote': f.excerpt.text if f.excerpt else 'Нет цитаты'}
              for sid, f in review.findings.items()]
    GRAPH(data={'papers': papers, 'steps': [asdict(step) for step in review.steps]},
          key='map-' + str(st.session_state.active))


def hypotheses(project, review):
    st.subheader('Рабочие гипотезы')
    st.caption('Генератор использует карточки CV и термины в цитатах NLP. '
               'Это проверяемые предположения. Статус присваивает исследователь.')
    candidates = [s for s in project.selected if review.findings[s].excerpt]
    if candidates:
        sid = st.selectbox('На основе статьи', candidates, format_func=title)
        finding = review.findings[sid]
        if sid in library().guides:
            st.write(library().guides[sid]['summary'])
        st.text(finding.excerpt.text)
        condition = st.text_input('Условия проверки, если хотите уточнить прогноз',
                                  placeholder='Например, на видео со слабым освещением',
                                  max_chars=200, key='scenario-' + sid)
        if st.button('Сгенерировать гипотезы', type='primary', disabled=len(project.ideas) >= 60):
            existing = {(h.sid, h.prediction) for h in project.ideas}
            new = [h for h in propose(finding, condition) if (h.sid, h.prediction) not in existing]
            new = new[:60-len(project.ideas)]
            if new:
                project.log('Гипотеза', f'Предложено гипотез · {len(new)}', sid)
                project.ideas.extend(new)
            else:
                st.info('Все предложения по этой работе уже сохранены.')
    else:
        st.info('Выберите хотя бы одну статью с цитатой.')
    states = ['Идея', 'Проверяю', 'Поддержана', 'Отклонена']
    for i in reversed(range(len(project.ideas))):
        h = project.ideas[i]
        with st.container(border=True):
            st.caption(f'H{i+1} · {title(h.sid)}')
            st.text(h.prediction)
            st.write('**Как проверить**')
            st.text(h.test)
            st.write('**Критерий опровержения**')
            st.text(h.reject)
            if st.button('В задачи журнала', key=f'plan-{i}'):
                project.log('Задача', f'H{i+1} · {h.prediction} {h.test}', h.sid)
                st.success('План записан в журнал.')
            with st.form('status-' + str(i)):
                status = st.selectbox('Статус', states, index=states.index(h.status), key=f'state-{i}')
                reason = st.text_input('Результат или обоснование решения', max_chars=1200, key=f'why-{i}')
                if st.form_submit_button('Записать решение'):
                    if not reason.strip():
                        st.warning('Добавьте обоснование для журнала.')
                    else:
                        project.log('Решение', f'H{i+1} · {status} · {reason.strip()}', h.sid)
                        h.status = status
                        st.success('Решение добавлено в журнал.')


def journal(project, review):
    st.subheader('Журнал лаборанта')
    st.caption('Записи хранятся в текущей сессии. Скачайте проект перед перезагрузкой страницы. Время в UTC.')
    with st.form('new-entry', clear_on_submit=True):
        a, b = st.columns([1, 2])
        kind = a.selectbox('Тип записи', ['Наблюдение', 'Задача', 'Решение'])
        sid = b.selectbox('Привязать к статье', [None] + review.ids,
                          format_func=lambda s: title(s) if s else 'Весь проект')
        text = st.text_area('Запись', placeholder='Что заметили, что решили или что проверить дальше?',
                            max_chars=3000, key='journal-text')
        if st.form_submit_button('Добавить запись', type='primary'):
            if text.strip():
                project.log(kind, text, sid)
            else:
                st.warning('Запись не может быть пустой.')
    a, b = st.columns([2, 1])
    needle = a.text_input('Поиск по журналу').strip().casefold()
    pending = b.checkbox('Только открытые задачи', key='journal-pending')
    shown = 0
    for i in reversed(range(len(project.entries))):
        e = project.entries[i]
        if pending and (e.kind != 'Задача' or e.done):
            continue
        source = title(e.sid) if e.sid else ''
        if needle not in (e.kind + ' ' + e.text + ' ' + source).casefold():
            continue
        shown += 1
        st.caption(f'{e.time} · {e.kind}' + (' · ' + source if source else ''))
        st.text(e.text)
        if e.kind == 'Задача':
            e.done = st.checkbox('Выполнено', value=e.done, key=f'task-{i}')
        st.divider()
    if not shown:
        st.info('По этому фильтру записей нет.')


def downloads(project, review):
    with st.sidebar:
        st.divider()
        st.markdown('**Сохранить работу**')
        st.download_button('Проект и журнал · JSON', project.export(), 'labestra-project.json',
                           'application/json', width='stretch')
        st.download_button('Отчёт · Markdown', report(project, review), 'labestra-review.md',
                           'text/markdown', width='stretch')
        st.download_button('Библиография · BibTeX', bibliography(review, project.selected),
                           'labestra.bib', 'application/x-bibtex', disabled=not project.selected,
                           width='stretch')


def reader(project, review):
    st.subheader('Читать в библиотеке')
    source_id = st.selectbox('Публикация', review.ids, format_func=title, key='reader-source')
    source = library().sources[source_id]
    st.caption(f'{source.origin} · {AVAILABILITY[source.availability]} · {source_id}')
    if source_id in library().authors:
        st.caption(', '.join(library().authors[source_id]) +
                   ' · [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/) · текст извлечён из PDF')
    fragments = library().passages.get(source_id, [])
    if not fragments:
        st.info('В библиотеке есть только описание этой работы.')
        return
    search = st.text_input('Найти в тексте', placeholder='Например, ablation', key='reader-query')
    matches = [f for f in fragments if search.strip().casefold() in f.text.casefold()]
    if not matches:
        st.info('Совпадений нет. Попробуйте более короткую фразу.')
        return
    cited = {q.fragment.fragment_id for _, q in evidence(review.findings[source_id])}
    def label(index):
        f = matches[index]
        return library().location(f) + (' · в обзоре' if f.fragment_id in cited else '')
    first = next((i for i, f in enumerate(matches) if f.fragment_id in cited), 0)
    index = st.selectbox('Фрагмент', list(range(len(matches))), index=first, format_func=label)
    f = matches[index]
    st.text(f.text)
    st.caption(f.fragment_id)
    if st.button('Сохранить фрагмент в журнал'):
        project.log('Наблюдение', library().location(f) + ' · ' + f.fragment_id + '\n' + f.text, source_id)
        st.success('Фрагмент добавлен в журнал.')
