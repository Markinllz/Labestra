"""Streamlit entry point for a separate Qwen study."""
import asyncio
import hmac
import os
from html import escape

import streamlit as st

from labestra.deep.model import DEFAULT_MODEL, MAX_CALLS, Stopped
from labestra.deep.worker import investigate
from web.workspace import GRAPH, stats


def graph(report, refs):
    chapter = st.selectbox('Раздел', report.chapters, format_func=lambda item: item.title)
    cited = {i for line in chapter.lines for i in line.ids}
    papers = {}
    for i in sorted(cited):
        fact = report.facts[i-1]
        papers[fact.paper.url] = dict(id=str(refs[i]), title=fact.paper.title,
                                      url=fact.paper.url, quote=fact.quote, chosen=True)
    steps = []
    for query, urls in chapter.searches.items():
        ids = [papers[url]['id'] for url in urls if url in papers]
        if ids:
            steps.append(dict(name='Поиск', query=query, ids=ids))
    st.caption('Слева запросы и расширение по цитированию, справа работы, вошедшие в раздел. '
               'Нажмите на работу, чтобы увидеть выдержку.')
    GRAPH(data={'papers': list(papers.values()), 'steps': steps}, key='qwen-graph')


def show(report):
    sources, refs = report.sources()
    st.html('<h2>' + escape(report.plan.title) + '</h2>')
    st.text(report.question)
    stats([(len(report.chapters), 'разделов'), (len(sources), 'источников'),
           (len(refs), 'цитат'), (report.calls, 'обращений к Qwen')])
    st.caption(report.model + (' · Поиск по пяти базам' if report.online else ' · Локальная библиотека'))
    if report.warnings:
        with st.expander(f'Ограничения прогона · {len(report.warnings)}'):
            for message in report.warnings:
                st.text(message)
    overview, chart, evidence, plan = st.tabs(['Отчёт', 'Граф поиска', 'Источники и цитаты', 'План'])
    with overview:
        def paragraph(line):
            labels = ' '.join(f'[{n}]' for n in dict.fromkeys(refs[i] for i in line.ids))
            st.html(f'<p>{escape(line.text)} <b>{labels}</b></p>')
        if report.introduction:
            paragraph(report.introduction)
        for chapter in report.chapters:
            st.html('<h3>' + escape(chapter.title) + '</h3>')
            for line in chapter.lines:
                paragraph(line)
        if report.conclusion:
            st.subheader('Вывод')
            paragraph(report.conclusion)
        st.caption('Сверьте выводы модели с цитатами. Совпадение текста не гарантирует верную интерпретацию.')
    with chart:
        graph(report, refs)
    with evidence:
        for n, paper in enumerate(sources, 1):
            st.html(f'<h4>[{n}] {escape(paper.title)}</h4>')
            for i, fact in enumerate(report.facts, 1):
                if refs.get(i) == n:
                    st.text(fact.fact)
                    st.caption('Тип свидетельства по оценке Qwen · ' + fact.evidence)
                    st.text(fact.quote)
            st.link_button('Открыть источник', paper.url, key=f'qwen-paper-{n}')
    with plan:
        for title, values in [('Аспекты', report.focus.axes), ('Ограничения', report.focus.ranges),
                              ('Сущности', report.focus.entities)]:
            if values:
                st.text(title + ' · ' + ', '.join(values))
        for topic in report.plan.sections:
            st.html('<h4>' + escape(topic.title) + '</h4>')
            st.text(topic.goal)
            st.text('\n'.join(topic.queries))
    st.download_button('Скачать отчёт и цитаты', report.markdown(), file_name='labestra-qwen.md',
                       mime='text/markdown')


def page(default_question):
    st.title('Deep Research · Qwen')
    st.write('Задайте вопрос. Qwen составит план, подберёт поисковые запросы и напишет обзор '
             'по выдержкам из научных работ.')
    with st.expander('Как проходит исследование'):
        st.markdown('''
1. Проверяем коды из вопроса по доступным базам.
2. Qwen составляет план из 1–5 разделов и 6–8 запросов на раздел.
3. Qwen выделяет аспекты, имена и числовые ограничения.
4. До трёх разделов обрабатываются параллельно. Поиск расширяется по цитированию
   и дополнительным запросам. Qwen выбирает статьи и извлекает факты. Программа
   сверяет цитаты и ссылки перед написанием разделов.
5. Проверяем, что указанные сущности встречаются в источниках.
6. Объединяем повторяющиеся источники.
7. Qwen пишет введение и вывод.
8. Qwen редактирует текст с сохранением привязки абзацев к источникам.
9. Проверяем номера ссылок и числа. Отчёт и цитаты можно скачать в Markdown.
''')
    code = os.getenv('LABESTRA_DEMO_ACCESS_CODE')
    configured = bool(os.getenv('LABESTRA_API_KEY') and code)
    if not configured:
        st.info('Для запуска нужны LABESTRA_API_KEY от OpenRouter и LABESTRA_DEMO_ACCESS_CODE '
                'в .env на сервере. После настройки перезапустите ./run.sh demo.')
    with st.form('qwen-study'):
        question = st.text_area('Исследовательский вопрос', default_question, max_chars=3000)
        online = st.checkbox('Искать также в arXiv, Semantic Scholar, Crossref и Europe PMC', value=True)
        st.caption(f"{os.getenv('LABESTRA_QWEN_MODEL') or DEFAULT_MODEL} · до {MAX_CALLS} платных обращений. "
                   'Вопрос и фрагменты работ отправляются через OpenRouter. При внешнем поиске базы '
                   'получают поисковые запросы. Отчёт хранится в текущей вкладке до следующего запуска.')
        access = st.text_input('Код доступа к Qwen', type='password')
        run = st.form_submit_button('Запустить исследование', type='primary', disabled=not configured)
    if run and configured:
        if not hmac.compare_digest(access.encode(), code.encode()):
            st.error('Неверный код доступа.')
            return
        st.session_state.pop('qwen_report', None)
        status = st.status('Исследование начато', expanded=True)
        try:
            report = asyncio.run(investigate(question, online, status.write))
        except Stopped as exc:
            status.update(label='Остановлено без отчёта', state='error')
            st.error(str(exc))
            return
        except ValueError:
            status.update(label='Проверьте идентификатор Qwen и настройки поиска.', state='error')
            return
        status.update(label='Исследование завершено', state='complete', expanded=False)
        st.session_state.qwen_report = report
    if 'qwen_report' in st.session_state:
        show(st.session_state.qwen_report)
