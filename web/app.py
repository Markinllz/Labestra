"""Web entrypoint: real local search, manual corpus selection, bounded J2."""

import atexit
from dataclasses import asdict
import hmac
import json
import os
from pathlib import Path
import sys
from urllib.parse import urlsplit

import streamlit as st

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from labestra.demo import LiveBudget, bundle, execute, open_data, saved_example
from labestra.kt4.telemetry import client_from_env
from labestra.schemas import ToolFailure
from labestra.runner import ROOT, publish

st.set_page_config(page_title='Labestra — научные источники', page_icon='📚', layout='wide')

# Only server-controlled settings are copied; user input never selects an endpoint/key.
for name in ('LABESTRA_API_KEY', 'LANGFUSE_BASE_URL', 'LANGFUSE_PUBLIC_KEY',
             'LANGFUSE_SECRET_KEY', 'LABESTRA_DEMO_ACCESS_CODE'):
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


st.title('Labestra')
st.write('Найдите научные статьи, выберите источники и проверьте основания ответа.')
st.caption('Поиск работает по локальной коллекции. Статьи на английском; поисковую фразу задаём явно.')

raw = None
try:
    raw, corpora, cases, sources, manifest, warnings = open_data()
    source_map = {s.source_id: s for s in sources}
    example = next(c for c in cases if c.case_id == 'dev-04')
    st.session_state.setdefault('records', {})
    if 'record' in st.session_state:
        previous = st.session_state.pop('record')
        st.session_state['records'][previous['result']['variant']] = previous
    st.session_state.setdefault('question', example.question)
    st.session_state.setdefault('query', example.search_query)
    with st.form('search'):
        st.text_area('Вопрос', key='question', max_chars=10000)
        st.text_input('Поисковая фраза на английском', key='query', max_chars=2000)
        submitted = st.form_submit_button('Найти статьи', type='primary')
    if submitted:
        clear_results()
        st.session_state.pop('selected_sources', None)
        if not st.session_state.query.strip() or not st.session_state.question.strip():
            st.warning('Введите вопрос и поисковую фразу.')
            st.session_state.pop('search_result', None)
        else:
            hits = raw.search_sources(st.session_state.query, {}, manifest['collection_id'])
            st.session_state.search_result = {
                'question': st.session_state.question.strip(), 'query': st.session_state.query.strip(),
                'ids': [s.source_id for s in hits]}
    search = st.session_state.get('search_result')
    if search:
        st.subheader('Источники')
        st.caption('Выберите статьи для ответа. Сохраните корпус, чтобы повторно использовать тот же набор.')
        if not search['ids']:
            st.info('По этой фразе источники не найдены. Уточните запрос.')
        else:
            availability = {'full_text': 'полный текст', 'abstract': 'только аннотация', 'metadata': 'только метаданные'}
            chosen = st.multiselect('Корпус ответа', search['ids'], default=search['ids'][:1],
                format_func=lambda sid: source_map[sid].title + ' · ' + availability[source_map[sid].availability],
                key='selected_sources', on_change=clear_results)
            with st.expander('Порядок найденных статей'):
                for rank, sid in enumerate(search['ids'], 1):
                    source = source_map[sid]
                    st.write(f'{rank}. {source.title}')
                    st.caption(sid + ' · ' + availability[source.availability])
                    source_link(asdict(source))
            st.download_button('Скачать выбранный корпус', json.dumps({
                'collection_id': manifest['collection_id'], 'source_ids': chosen,
                'question': search['question'], 'search_query': search['query']}, ensure_ascii=False, indent=2),
                file_name='labestra-corpus.json', mime='application/json', disabled=not chosen)
            st.subheader('Ответ по выбранным источникам')
            if st.button('Получить цитаты', disabled=not chosen):
                with st.spinner('Читаем фрагменты…'):
                    remember(execute(search['question'], search['query'], chosen))
            with st.expander('Подготовить ответ с моделью'):
                configured = all(os.environ.get(n) for n in ('LABESTRA_API_KEY', 'LANGFUSE_BASE_URL',
                    'LANGFUSE_PUBLIC_KEY', 'LANGFUSE_SECRET_KEY', 'LABESTRA_DEMO_ACCESS_CODE'))
                st.caption('Ответ требует проверки человеком. Лимит одного запуска — $0.05; максимум два вызова, включая исправление.')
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
                                remember(execute(search['question'], search['query'], chosen,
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
except (ValueError, OSError, ToolFailure):
    st.error('Не удалось выполнить операцию. Проверьте данные, настройки и доступность API; секреты не выводятся.')
finally:
    if raw is not None:
        raw.close()
