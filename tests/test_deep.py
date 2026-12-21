"""Exercise the Qwen pipeline with no outbound network or paid model calls."""
import asyncio
from collections import Counter
import json
import os
import unittest
from unittest.mock import patch

import httpx

from labestra.deep.catalog import Catalog, Paper
from labestra.deep.model import DEFAULT_MODEL, TASKS, Qwen, Stopped
from labestra.deep.worker import Worker
from labestra.kt4.contracts import ModelReply
from labestra.runner import ROOT


class Script:
    model_id = DEFAULT_MODEL

    def __init__(self, **overrides):
        self.calls = []
        self.overrides = overrides
        self.parallel = self.peak = 0

    async def complete(self, messages, **kwargs):
        stage = next(k for k, spec in TASKS.items() if messages[0]['text'].startswith(spec[3]))
        self.calls.append(stage)
        data = json.loads(messages[1]['text'])
        line = {'text': 'RocketQA исследует поиск пассажей.', 'ids': [1]}
        topic = dict(title='Поиск', goal='Разобрать подход',
                     queries=['RocketQA ' + q for q in ['training', 'retrieval', 'dense', 'questions', 'passage', 'DPR']])
        result = {
            'plan': dict(title='Обзор RocketQA', sections=[topic]),
            'focus': dict(axes=['retrieval', 'training'], ranges=[], entities=['RocketQA']),
            'gaps': dict(queries=['RocketQA results']), 'select': dict(ids=[1]),
            'filter': dict(ids=[1]), 'write': dict(lines=[line]),
            'assemble': dict(introduction=line, conclusion=line),
            'edit': dict(texts=data.get('texts', [])),
        }.get(stage)
        if stage == 'facts':
            self.parallel += 1
            self.peak = max(self.peak, self.parallel)
            await asyncio.sleep(.01)
            self.parallel -= 1
            result = dict(facts=[dict(paper=1, fact=line['text'], quote=data['papers'][0]['text'][:100],
                                      evidence='observation')])
        if stage in self.overrides:
            result = self.overrides[stage](data, result)
        return ModelReply(json.dumps(result), 10, 2, self.model_id)


class ResearchTests(unittest.IsolatedAsyncioTestCase):
    async def run_script(self, script, question='Что предлагает RocketQA?'):
        async with Catalog(None, online=False) as catalog:
            return await Worker(script, catalog).run(question)

    async def test_real_index_parallelism_short_plan_and_common_bibliography(self):
        script = Script(plan=lambda _, plan: plan | {'sections': plan['sections'] * 5})
        report = await self.run_script(script)
        self.assertEqual(len(report.chapters), 4)
        self.assertEqual(script.peak, 3)
        self.assertEqual([c.lines[0].ids for c in report.chapters], [[1], [2], [3], [4]])
        sources, refs = report.sources()
        self.assertEqual(refs, {1: 1, 2: 1, 3: 1, 4: 1})
        self.assertEqual(len(sources), 1)
        self.assertIn('RocketQA:', sources[0].title)
        self.assertEqual(report.markdown().count('https://aclanthology.org/'), 1)
        self.assertIn(report.facts[0].quote, ' '.join(sources[0].text.split()))
        self.assertEqual(report.calls, len(script.calls))
        self.assertEqual(set(script.calls), set(TASKS) - {'filter'})

    async def test_missing_code_stops_before_paid_calls(self):
        script = Script()
        with self.assertRaisesRegex(Stopped, 'QZX-917'):
            await self.run_script(script, 'Что такое QZX-917?')
        self.assertFalse(script.calls)

    async def test_missing_entity_stops_before_assembly(self):
        script = Script(focus=lambda *_: dict(axes=[], entities=['OtherModel'], ranges=[]))
        with self.assertRaisesRegex(Stopped, 'имена'):
            await self.run_script(script, 'Сравнить RocketQA с OtherModel')
        self.assertNotIn('assemble', script.calls)

    async def test_unverified_claims_never_reach_writer(self):
        for wrong in [dict(quote='A fabricated statement with no support.'), dict(paper=300),
                      dict(fact='Точность составила 98.765%.')]:
            script = Script(facts=lambda _, out: dict(facts=[out['facts'][0] | wrong]))
            with self.assertRaisesRegex(Stopped, 'Нет разделов'):
                await self.run_script(script)
            self.assertNotIn('write', script.calls)

    async def test_ranges_fail_closed(self):
        script = Script(focus=lambda _, out: out | dict(ranges=['10–20%']), filter=lambda *_: dict(ids=[]))
        with self.assertRaises(Stopped):
            await self.run_script(script, 'RocketQA 10–20%')
        self.assertIn('filter', script.calls)
        self.assertNotIn('write', script.calls)

    async def test_timeouts_bad_refs_and_edit_cannot_inject_citations(self):
        def timeout(*_):
            raise TimeoutError
        for invalid in [timeout, lambda *_: dict(lines=[dict(text='Выдумка', ids=[66])])]:
            script = Script(write=invalid, assemble=timeout,
                            edit=lambda *_: dict(texts=['Придумано [99] https://example.com']))
            report = await self.run_script(script)
            self.assertIn('списком фактов', report.markdown())
            self.assertNotIn('Выдумка', report.markdown())
            self.assertNotIn('[99]', report.markdown())
            self.assertIsNone(report.introduction)

    async def test_failed_source_fetch_uses_reserve(self):
        async with Catalog(None, online=False) as catalog:
            rejected = []
            async def available(p):
                if not rejected:
                    rejected.append(p.url)
                    return False
                return True
            catalog.available = available
            script = Script(focus=lambda _, out: out | dict(entities=[]))
            report = await Worker(script, catalog).run('Поиск пассажей')
            self.assertNotIn(rejected[0], report.markdown())
            self.assertEqual(script.calls.count('facts'), 2)

    def test_other_models_rejected(self):
        script = Script()
        script.model_id = 'other/model'
        with self.assertRaises(ValueError):
            Qwen(script)


class ProviderTests(unittest.IsolatedAsyncioTestCase):
    async def test_throttling_disables_only_the_failing_host(self):
        calls = []
        def handle(request):
            calls.append(request.url.host)
            if request.url.host == 'api.semanticscholar.org':
                self.assertEqual(request.headers.get('x-api-key'), 'test-key')
                return httpx.Response(429)
            self.assertNotIn('x-api-key', request.headers)
            return httpx.Response(200, json={'message': {'items': []}})
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client, Catalog(client) as c:
            c.providers = {name: c.providers[name] for name in ['Labestra', 'Semantic Scholar', 'Crossref']}
            with patch.dict(os.environ, LABESTRA_S2_KEY='test-key'):
                self.assertTrue(await c.search('RocketQA'))
                self.assertTrue(await c.search('RocketQA training'))
            self.assertEqual(calls.count('api.semanticscholar.org'), 1)
            self.assertEqual(calls.count('api.crossref.org'), 2)
            self.assertTrue(c.warnings)

    async def test_all_catalogs_graph_full_text_cache_and_url_boundary(self):
        counts = Counter()
        row = dict(title='RocketQA semantic', paperId='f' * 40, abstract='passage retrieval')
        async def handle(request):
            path = request.url.path
            counts[path] += 1
            if path.endswith('/works'):
                paper = {'type': 'journal-article', 'title': ['RocketQA crossref'], 'DOI': '10.1234/ab',
                         'abstract': '<p>abstract</p>'}
                return httpx.Response(200, json={'message': {'items': [paper]}})
            if path.endswith('/paper/search'):
                return httpx.Response(200, json={'data': [row]})
            if path.endswith('/references') or path.endswith('/citations'):
                field = 'citedPaper' if path.endswith('/references') else 'citingPaper'
                return httpx.Response(200, json={'data': [{field: row}]})
            if path.endswith('/rest/search'):
                item = dict(title='RocketQA PMC', pmcid='PMC123', isOpenAccess='Y')
                return httpx.Response(200, json={'resultList': {'result': [item]}})
            if path.endswith('/fullTextXML'):
                return httpx.Response(200, text='<body>' + 'article text ' * 90 + '</body>')
            if path.endswith('/query'):
                return httpx.Response(200, text='<feed xmlns="http://www.w3.org/2005/Atom"><entry>'
                    '<id>http://arxiv.org/abs/2501.12345v1</id><title>RocketQA arxiv</title>'
                    '<summary>arxiv abstract</summary></entry></feed>')
            if path.startswith('/html/'):
                return httpx.Response(404)
            if path.startswith('/10.1234'):
                return httpx.Response(302, headers={'Location': 'https://example.org/article'})
            raise AssertionError(path)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client, Catalog(client) as c:
            a, b = await asyncio.gather(c.search('RocketQA'), c.search('RocketQA'))
            self.assertEqual(a, b)
            self.assertEqual(sum(counts.values()), 4)
            by_origin = {p.origin: p for p in a}
            self.assertEqual(set(by_origin), set(c.providers))
            self.assertEqual(len(await c.neighbors(by_origin['Semantic Scholar'])), 2)
            self.assertTrue((await c.read(by_origin['Europe PMC'])).startswith('article text'))
            self.assertEqual(await c.read(by_origin['arXiv']), 'arxiv abstract')
            self.assertTrue(await c.available(by_origin['Crossref']))
            self.assertFalse(await c.available(Paper('X', 'http://localhost/', '', 'X')))


try:
    from streamlit.testing.v1 import AppTest
except ImportError:
    AppTest = None


@unittest.skipIf(AppTest is None, 'Requires the demo environment')
class WebTests(unittest.TestCase):
    def test_switch_keeps_local_selection(self):
        app = AppTest.from_file(str(ROOT / 'web/app.py'), default_timeout=30).run()
        for label in ['Сегментация видео', 'Deep Research']:
            next(b for b in app.button if b.label == label).click().run()
        chosen = app.multiselect[0].value
        question = app.text_input[0].value
        app.radio[0].set_value('Deep Research · Qwen').run()
        self.assertEqual(app.text_area[0].value, question)
        app.radio[0].set_value('Локальная библиотека').run()
        self.assertFalse(app.exception)
        self.assertEqual(app.text_input[0].value, question)
        self.assertEqual(app.multiselect[0].value, chosen)

    def test_qwen_page_access_report_and_graph(self):
        app = AppTest.from_file(str(ROOT / 'web/app.py'), default_timeout=30)
        with patch.dict(os.environ, LABESTRA_API_KEY='unused', LABESTRA_DEMO_ACCESS_CODE='test'), \
                patch('labestra.deep.worker.SDKModel', return_value=Script()):
            app.run()
            app.radio[0].set_value('Deep Research · Qwen').run()
            app.checkbox[0].uncheck()
            app.button[0].click().run()
            self.assertIn('Неверный код', app.error[0].value)
            app.text_input[0].input('test')
            app.button[0].click().run()
            self.assertFalse(app.exception)
            self.assertFalse(app.error)
            self.assertIn('Граф поиска', [tab.label for tab in app.tabs])
            self.assertIn('RocketQA', app.session_state.qwen_report.markdown())
            app.radio[0].set_value('Локальная библиотека').run()
            self.assertFalse(app.exception)
