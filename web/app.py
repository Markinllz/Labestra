"""Local paper research, lab notebook and optional bounded J2 answers."""

import atexit
import hmac
import json
import os
from pathlib import Path
from html import escape
import sys
from urllib.parse import urlsplit

import streamlit as st

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from labestra.demo import LiveBudget, bundle, execute, saved_example
from labestra.library import library
from labestra.notebook import start, restore
from labestra.research import Request, research
from web import workspace as ui
from labestra.kt4.telemetry import client_from_env
from labestra.schemas import ToolFailure
from labestra.runner import ROOT, publish

st.set_page_config(page_title='Labestra — научные источники', page_icon='📚', layout='wide')

# Only server-controlled settings are copied; user input never selects an endpoint/key.
for name in ('LABESTRA_API_KEY', 'LANGFUSE_BASE_URL', 'LANGFUSE_PUBLIC_KEY',
             'LANGFUSE_SECRET_KEY', 'LABESTRA_DEMO_ACCESS_CODE', 'LABESTRA_QWEN_MODEL', 'LABESTRA_S2_KEY'):
    try:
        value = st.secrets.get(name)
    except (FileNotFoundError, st.errors.StreamlitSecretNotFoundError):
        value = None
    if value and name not in os.environ:
        os.environ[name] = str(value)


@st.cache_resource
def live_budget():
    return LiveBudget(.50)


@st.cache_resource
def telemetry_client():
    client = client_from_env()
    atexit.register(client.shutdown)
    return client


def clear_results():
    st.session_state['records'] = {}
    st.session_state.pop('record', None)


def remember(record):
    variant = record['result']['variant']
    st.session_state.setdefault('records', {})[variant] = record
    current()[0].log('Ответ', f"{variant} · {record['result']['status']} · {record['result']['run_id']}")
    try:
        publish(ROOT / 'runs/local/web' / record['result']['run_id'], record['payload'])
    except OSError:
        st.warning('Результат показан, но сохранить его на диск не удалось. Скачайте ZIP.')


def source_link(source):
    url = source.get('url')
    if url and urlsplit(url).scheme == 'https':
        st.link_button('Открыть публикацию', url)


def show_record(record):
    result = record['result']
    if record.get('saved'):
        st.info('Сохранённый реальный dev-прогон от 15 декабря. Новый запрос к модели не выполняется.')
        st.write(record['question'])
    variant = 'Ответ модели — проверьте основания' if result['variant'] == 'system' else 'Дословные цитаты без модели'
    st.subheader(variant)
    if result['status'] in ('failed', 'budget_exceeded', 'cancelled'):
        st.warning('Ответ не подготовлен. Причина: ' + result['stop_reason'])
    if result['variant'] == 'system' or not result['claims']:
        st.write(result['answer'])
    for number, claim in enumerate(result['claims'], 1):
        if result['variant'] == 'baseline':
            st.write(claim['text'])
            label = 'Источник цитаты ' + str(number)
        else:
            label = claim['claim_id'] + ': ' + claim['text']
        with st.expander(label, expanded=False):
            for evidence in claim['evidence']:
                fragment = record['evidence'].get(evidence['fragment_id'])
                if fragment:
                    source = record['sources'].get(fragment['source_id'], {})
                    st.caption(source.get('title', fragment['source_id']) + ' · ' + fragment['location'])
                    st.text(fragment['text'])
                    relation = {'supports': 'подтверждает', 'contradicts': 'противоречит', 'uncertain': 'неоднозначно'}[evidence['relation']]
                    st.caption('Связь: ' + relation + ' · ' + fragment['fragment_id'])
                    source_link(source)
    for limitation in result['limitations']:
        st.caption(limitation)
    usage = result['usage']
    st.caption(f"Статус: {result['status']} · {result['stop_reason']} · "
               f"Время: {result['duration_seconds']:.3f} с · Вызовов модели: {usage['llm_calls']} · "
               f"Расчётный расход: {usage['cost']} {usage['currency']}")
    if not record.get('saved'):
        st.download_button('Скачать результат и события', bundle(record),
                           file_name=result['run_id'] + '.zip', mime='application/zip',
                           key='download-' + result['run_id'])
    with st.expander('События выполнения'):
        for line in record['payload'].get('events.jsonl', '').splitlines():
            event = json.loads(line)
            st.write(event['name'], event.get('event_type', ''), event.get('output') or event.get('error') or '')


def answers(request, chosen):
    st.download_button('Скачать выбранный корпус', json.dumps({
        'collection_id': library().collection_id, 'source_ids': chosen,
        'question': request.question, 'search_query': request.query}, ensure_ascii=False, indent=2),
        file_name='labestra-corpus.json', mime='application/json', disabled=not chosen)
    st.subheader('Ответ по выбранным источникам')
    if st.button('Получить цитаты', disabled=not chosen):
        with st.spinner('Читаем фрагменты…'):
            remember(execute(request.question, request.query, chosen))
    with st.expander('Подготовить ответ с моделью'):
        configured = all(os.environ.get(n) for n in ('LABESTRA_API_KEY', 'LANGFUSE_BASE_URL',
            'LANGFUSE_PUBLIC_KEY', 'LANGFUSE_SECRET_KEY', 'LABESTRA_DEMO_ACCESS_CODE'))
        st.caption('Эта кнопка отправляет вопрос и фрагменты настроенной модели и в Langfuse. '
                   'Ответ требует проверки человеком. Лимит одного запуска — $0.05; максимум два вызова, включая исправление.')
        access = st.text_input('Код доступа к генерации', type='password', key='live_access', max_chars=256)
        if not configured:
            st.info('Live-генерация не подключена. Поиск, цитаты и сохранённый пример доступны.')
        if st.button('Подготовить ответ', disabled=not chosen or not configured):
            if not hmac.compare_digest(access.encode(), os.environ.get('LABESTRA_DEMO_ACCESS_CODE', '').encode()):
                st.error('Неверный код доступа.')
            else:
                client = telemetry_client()
                try:
                    with st.spinner('Готовим ответ и сохраняем trace…'):
                        remember(execute(request.question, request.query, chosen,
                            live=True, client=client, budget=live_budget()))
                finally:
                    client.flush()
    records = st.session_state['records']
    if len(records) == 2:
        model_column, quote_column = st.columns(2)
        with model_column:
            show_record(records['system'])
        with quote_column:
            show_record(records['baseline'])
    elif records:
        show_record(next(iter(records.values())))
    with st.expander('Сохранённый пример ответа модели'):
        if st.button('Открыть сохранённый dev-пример'):
            show_record(saved_example())


state = st.session_state
SCOPES = {'all': 'Вся библиотека', 'arxiv': 'Computer vision', 'acl': 'NLP и поиск'}
EXAMPLES = [
    ('Стратегии RocketQA', 'Какие три стратегии обучения предлагает RocketQA?',
     'RocketQA technical contributions', 'acl'),
    ('Сегментация видео', 'Как сохранить точность масок при перекрытии объектов в видео?',
     'video object segmentation motion memory', 'arxiv'),
    ('Генерация видео', 'Как оценить согласованность кадров при генерации видео?',
     'video generation temporal consistency diffusion', 'arxiv'),
    ('Оценка RAG', 'Какие метрики используют для оценки достоверности RAG?',
     'RAG faithfulness evaluation', 'acl'),
]


def current():
    return state.studies[state.active]


def fill(question, query, scope):
    state.question, state.query, state.scope = question, query, scope


def activate(index):
    if state.get('active') is not None:
        state.outputs[state.active] = state.records
    state.active = index
    state.records = state.outputs.get(index, {})
    project, _ = current()
    state.selected_sources = project.selected.copy()
    req = project.request
    fill(req.question, req.query, req.scope)
    # Drop transient controls so one project cannot inherit another project’s decisions.
    for key in list(state):
        if key.startswith(('task-', 'state-', 'why-', 'journal-', 'reader-', 'scenario-')):
            state.pop(key)


def select_project():
    activate(state.picker)


def add_project(pair):
    state.studies.append(pair)
    activate(len(state.studies) - 1)
    state.picker = state.active


def update_sources():
    project, _ = current()
    project.log('Корпус', ', '.join(state.selected_sources) or 'Выбор снят')
    project.selected = state.selected_sources.copy()
    clear_results()


def sidebar():
    with st.sidebar:
        data = library()
        ui.stats([(len(data.sources), 'статей'), (len(data.authors), 'по CV')])
        if state.studies:
            labels = [f'{i+1}. ' + study[0].request.question[:70] for i, study in enumerate(state.studies)]
            st.selectbox('Исследования в сессии', list(range(len(state.studies))),
                         format_func=labels.__getitem__,
                         key='picker', on_change=select_project)
        with st.expander('Открыть проект'):
            upload = st.file_uploader('Файл Labestra', type='json', max_upload_size=8)
            if st.button('Восстановить', disabled=not upload):
                try:
                    state.pending = restore(upload.getvalue())
                    st.rerun()
                except (ValueError, ToolFailure):
                    st.error('Проверьте формат файла и версию коллекции.')
        st.divider()
        st.caption('ПРИМЕРЫ ИССЛЕДОВАНИЙ')
        for label, question, query, scope in EXAMPLES:
            st.button(label, on_click=fill, args=(question, query, scope), width='stretch')
        st.caption('Поиск выполняется локально. Примеры подставляют вопрос и ключевые слова.')


def main():
    st.html((ROOT / 'web/style.css').read_text())
    state.setdefault('studies', [])
    state.setdefault('outputs', {})
    state.setdefault('records', {})
    if 'question' not in state:
        fill(*EXAMPLES[0][1:3], 'all')
    if 'pending' in state:
        add_project(state.pop('pending'))
    with st.sidebar:
        st.html('<div class="brand">Labestra</div>')
        mode = st.radio('Режим', ['Локальная библиотека', 'Deep Research · Qwen'])
    if mode == 'Deep Research · Qwen':
        from web.deep import page
        # Streamlit removes widget state when the local form is hidden.
        for name in ('question', 'query', 'scope', 'picker', 'selected_sources'):
            if name in state:
                state[name] = state[name]
        page(state.question)
        return
    sidebar()
    st.html('<div class="eyebrow">Локальная библиотека</div>')
    if not state.studies:
        st.title('Исследование литературы')
        st.write('Соберите обзор по статьям, сопоставьте результаты и наметьте следующую проверку.')
    with st.expander('Новый поиск', expanded=not state.studies or state.question != current()[0].request.question):
        with st.form('search', border=False):
            st.text_input('Исследовательский вопрос', key='question', max_chars=10000)
            a, b = st.columns([2, 1])
            a.text_input('Ключевые слова на английском', key='query', max_chars=1000)
            b.selectbox('Коллекция', list(SCOPES), format_func=SCOPES.get, key='scope')
            with st.container(horizontal=True):
                deep = st.form_submit_button('Deep Research', type='primary', icon=':material/hub:')
                quick = st.form_submit_button('Найти статьи', icon=':material/search:')
            st.caption('Deep Research расширяет запрос по названиям статей и ищет ограничения. '
                       'Обычный поиск выполняет один запрос.')
    if quick or deep:
        try:
            request = Request(question=state.question, query=state.query, deep=deep, scope=state.scope)
            with st.spinner('Сопоставляем статьи и проверяем фрагменты…'):
                review = research(request)
            state.pending = (start(review), review)
            st.rerun()
        except (ValueError, ToolFailure):
            st.warning('Введите вопрос и поисковую фразу до 100 слов.')
            return
    if not state.studies:
        st.subheader('В библиотеке')
        st.caption('Откройте раздел и выберите работу, чтобы найти связанные публикации.')
        for scope, name in [('arxiv', 'Computer vision'), ('acl', 'NLP и поиск')]:
            papers = [s for s in library().sources.values() if s.source_id.startswith(scope + ':')]
            with st.expander(f'{name} · {len(papers)}'):
                for s in papers:
                    st.button(s.title, key=s.source_id, type='tertiary', on_click=fill,
                              args=('Какие методы и ограничения описаны в работе «' + s.title + '»?',
                                    s.title, scope))
        return
    project, review = current()
    st.html('<h3>' + escape(project.request.question) + '</h3>')
    mode = 'Deep Research' if project.request.deep else 'Поиск'
    st.html('<div class="query">' + mode + ' · ' + SCOPES[project.request.scope] +
            ' · ' + escape(project.request.query) + '</div>')
    if review.ids:
        with st.expander(f'Изменить корпус · выбрано {len(project.selected)} из {len(review.ids)} работ'):
            st.multiselect('Работы для анализа', review.ids, format_func=ui.title,
                           key='selected_sources', on_change=update_sources)
        tabs = st.tabs(['Обзор', 'Граф поиска', 'Сравнение', 'Гипотезы', 'Журнал лаборанта', 'Ответ и цитаты', 'Чтение'],
                       key='views-' + str(state.active))
        with tabs[0]:
            ui.overview(project, review)
        with tabs[1]:
            ui.graph(project, review)
        with tabs[2]:
            ui.compare(project, review)
        with tabs[3]:
            ui.hypotheses(project, review)
        with tabs[5]:
            answers(project.request, project.selected)
        with tabs[6]:
            ui.reader(project, review)
        with tabs[4]:
            ui.journal(project, review)
    else:
        st.info('Совпадений нет. Попробуйте другие ключевые слова или расширьте коллекцию.')
        ui.journal(project, review)
    ui.downloads(project, review)


try:
    main()
except (ValueError, OSError, ToolFailure):
    st.error('Операция не выполнена. Проверьте настройки и данные. Содержимое секретов скрыто.')
