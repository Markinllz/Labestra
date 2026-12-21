"""Real-data web path and process-wide accounting without paid calls."""

import io
import json
import socket
import unittest
from unittest.mock import patch
import zipfile

from labestra.demo import LiveBudget, bundle, execute, saved_example
from labestra.runner import ROOT


class DemoTests(unittest.TestCase):
    def test_real_corpus_quotes_and_download_without_network(self):
        with patch.object(socket.socket, 'connect', side_effect=AssertionError('network forbidden')):
            record = execute('Какие стратегии предлагает RocketQA?', 'RocketQA technical contributions',
                             ['acl:2021.naacl-main.466'])
        result = record['result']
        self.assertEqual(result['stop_reason'], 'draft_ready')
        self.assertEqual(result['usage']['llm_calls'], 0)
        self.assertTrue(result['claims'])
        for claim in result['claims']:
            fragment = record['evidence'][claim['evidence'][0]['fragment_id']]
            self.assertIn(claim['text'], fragment['text'])
        with zipfile.ZipFile(io.BytesIO(bundle(record))) as archive:
            self.assertIn('observations.jsonl', archive.namelist())
            self.assertEqual(json.loads(archive.read('result.json'))['run_id'], result['run_id'])

    def test_foreign_source_and_empty_question_are_rejected(self):
        with self.assertRaises(ValueError):
            execute('Question', 'query', ['unknown-source'])
        with self.assertRaises(ValueError):
            execute('', 'query', ['acl:2021.naacl-main.466'])

    def test_shared_budget_includes_concurrent_reservations_and_actual_usage(self):
        budget = LiveBudget(.1)
        budget.reserve(.06)
        with self.assertRaises(ValueError):
            budget.reserve(.05)
        budget.settle(.06, .02)
        budget.reserve(.08)
        budget.settle(.08, .08)
        with self.assertRaises(ValueError):
            budget.reserve(.01)

    def test_unknown_usage_blocks_further_live_requests(self):
        budget = LiveBudget()
        budget.reserve(.05)
        budget.settle(.05, None)
        with self.assertRaises(ValueError):
            budget.reserve(.01)
        budget = LiveBudget()
        budget.reserve(.05)
        budget.settle(.05, float('nan'))
        with self.assertRaises(ValueError):
            budget.reserve(.01)

    def test_saved_example_is_identified_and_has_resolvable_evidence(self):
        record = saved_example()
        self.assertTrue(record['saved'])
        self.assertEqual(record['result']['mode'], 'live')
        for claim in record['result']['claims']:
            for evidence in claim['evidence']:
                self.assertIn(evidence['fragment_id'], record['evidence'])


try:
    from streamlit.testing.v1 import AppTest
except ImportError:
    AppTest = None


@unittest.skipIf(AppTest is None, 'Install the demo extra for web tests')
class WebTests(unittest.TestCase):
    def test_search_selection_quotes_and_saved_example(self):
        app = AppTest.from_file(str(ROOT / 'web/app.py'), default_timeout=30).run()
        self.assertFalse(app.exception)
        next(b for b in app.button if b.label == 'Найти статьи').click().run()
        self.assertFalse(app.exception)
        self.assertTrue(app.multiselect[0].value)
        next(b for b in app.button if b.label == 'Получить цитаты').click().run()
        self.assertFalse(app.exception)
        self.assertTrue(any('Дословные цитаты' in h.value for h in app.subheader))
        self.assertEqual(app.session_state.records['baseline']['result']['usage']['llm_calls'], 0)
        app.multiselect[0].set_value([]).run()
        self.assertEqual(app.session_state.records, {})
        next(b for b in app.button if b.label == 'Открыть сохранённый dev-пример').click().run()
        self.assertFalse(app.exception)
        self.assertTrue(any('Сохранённый реальный' in m.value for m in app.info))

    def test_quotes_preserve_existing_model_answer_without_another_generation(self):
        import copy
        model_record = copy.deepcopy(saved_example())
        model_record['saved'] = False
        model_record['result']['run_id'] = 'ui-regression-model'
        model_record['result']['answer'] = 'Previously generated answer retained.'
        app = AppTest.from_file(str(ROOT / 'web/app.py'), default_timeout=30).run()
        next(b for b in app.button if b.label == 'Найти статьи').click().run()
        app.session_state['records'] = {'system': model_record}
        with patch('labestra.runner.publish') as publish_result, \
                patch('labestra.demo.SDKModel', side_effect=AssertionError('No additional model call')):
            next(b for b in app.button if b.label == 'Получить цитаты').click().run()
        self.assertFalse(app.exception)
        self.assertEqual(set(app.session_state.records), {'baseline', 'system'})
        self.assertEqual(app.session_state.records['system']['result']['answer'],
                         'Previously generated answer retained.')
        self.assertTrue(any('Ответ модели' in h.value for h in app.subheader))
        self.assertTrue(any('Дословные цитаты' in h.value for h in app.subheader))
        self.assertEqual(publish_result.call_count, 1)
        self.assertEqual(publish_result.call_args[0][0].parent, ROOT / 'runs/local/web')

    def test_wrong_access_code_cannot_start_paid_generation(self):
        settings = {name: 'dummy-no-network' for name in ('LABESTRA_API_KEY', 'LANGFUSE_BASE_URL',
                    'LANGFUSE_PUBLIC_KEY', 'LANGFUSE_SECRET_KEY', 'LABESTRA_DEMO_ACCESS_CODE')}
        with patch.dict('os.environ', settings, clear=True), \
                patch('labestra.kt4.telemetry.client_from_env') as client:
            app = AppTest.from_file(str(ROOT / 'web/app.py'), default_timeout=30).run()
            next(b for b in app.button if b.label == 'Найти статьи').click().run()
            next(t for t in app.text_input if t.key == 'live_access').input('неверный код').run()
            next(b for b in app.button if b.label == 'Подготовить ответ').click().run()
            self.assertFalse(app.exception)
            self.assertTrue(any('Неверный код' in e.value for e in app.error))
            client.assert_not_called()

    def test_live_request_stays_disabled_without_server_credentials(self):
        with patch.dict('os.environ', {}, clear=True):
            app = AppTest.from_file(str(ROOT / 'web/app.py'), default_timeout=30)
            # Override local Secrets so this scenario also works on configured machines.
            app.secrets = {name: '' for name in ('LABESTRA_API_KEY', 'LANGFUSE_BASE_URL',
                'LANGFUSE_PUBLIC_KEY', 'LANGFUSE_SECRET_KEY', 'LABESTRA_DEMO_ACCESS_CODE')}
            app.run()
            next(b for b in app.button if b.label == 'Найти статьи').click().run()
            button = next(b for b in app.button if b.label == 'Подготовить ответ')
            self.assertTrue(button.disabled)
            self.assertFalse(app.exception)
