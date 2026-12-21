"""Offline end-to-end checks against real papers and the preserved ACL fixtures."""
from hashlib import sha256
import json
import socket
import unittest
from unittest.mock import patch

from labestra.demo import execute
from labestra.library import library
from labestra.notebook import bibliography, evidence, propose, report, restore, start
from labestra.research import Request, research
from labestra.runner import ROOT

VIDEO = Request(question='Как сохранить маски при перекрытии объекта в видео?',
                query='video object segmentation motion memory', deep=True, scope='arxiv')


class ResearchTests(unittest.TestCase):
    def test_vision_provenance_coverage_and_page_coordinates(self):
        data = library()
        self.assertEqual(len(data.sources), 70)
        self.assertEqual(len(data.guides), 40)
        self.assertEqual(len({s.sha256 for s in data.sources.values() if s.source_id in data.guides}), 40)
        for sid, guide in data.guides.items():
            source = data.sources[sid]
            with self.subTest(paper=sid):
                record = json.loads((ROOT / source.snapshot_path).read_bytes())
                self.assertTrue(all(guide.values()))
                self.assertTrue(data.authors[sid])
                self.assertEqual(record['license'], 'https://creativecommons.org/licenses/by/4.0/')
                self.assertRegex(record['pdf_sha256'], '^[a-f0-9]{64}$')
                self.assertTrue(source.url.endswith(record['id'] + 'v' + str(record['version'])))
                text = '\n'.join(record['pages'])
                self.assertEqual(sha256(text.encode()).hexdigest(), source.sha256)
                self.assertGreater(len(text), 5000)
                for f in data.passages[sid]:
                    _, a, b = f.location.split(':')
                    self.assertEqual(text[int(a):int(b)], f.text)
                    self.assertIn(f.text, record['pages'][data.pages[f.fragment_id] - 1])

    def test_three_steps_and_citations_are_grounded_without_network(self):
        with patch.object(socket.socket, 'connect', side_effect=AssertionError('network')):
            review = research(VIDEO)
            self.assertEqual(len(review.steps), 3)
            self.assertEqual(len({s.query for s in review.steps}), 3)
            self.assertIn('MoSAM', review.findings[review.ids[0]].source.title)
            self.assertEqual({sid for step in review.steps for sid in step.ids}, set(review.ids))
            self.assertTrue(review.steps[-1].ids)
            for sid in review.steps[-1].ids:
                self.assertTrue(review.findings[sid].caveat)
            for sid, f in review.findings.items():
                self.assertTrue(sid.startswith('arxiv:'))
                for _, q in evidence(f):
                    self.assertIn(q.fragment, library().passages[sid])
                    self.assertIn(q.text, q.fragment.text)
            record = execute(VIDEO.question, VIDEO.query, review.ids[:1])
            self.assertEqual(record['result']['usage']['llm_calls'], 0)
            self.assertTrue(record['evidence'])
            for fragment in record['evidence'].values():
                self.assertEqual(fragment['source_id'], review.ids[0])

    def test_empty_search_does_not_invent_findings(self):
        request = Request(question='q', query='notawordxyzabcdef', deep=True)
        review = research(request)
        self.assertEqual(review.ids, [])
        self.assertEqual(len(review.steps), 1)
        with self.assertRaises(ValueError):
            research(Request(question='q', query='***', deep=True))

    def test_project_is_portable_isolated_and_validated(self):
        review = research(VIDEO)
        project = start(review)
        sid = project.selected[0]
        project.ideas = propose(review.findings[sid])
        self.assertGreaterEqual(len(project.ideas), 2)
        self.assertIn('память', project.ideas[0].prediction)
        custom = propose(review.findings[sid], 'при слабом освещении')
        self.assertIn('при слабом освещении', custom[1].prediction)
        project.ideas[0].status = 'Проверяю'
        project.log('Задача', 'Проверить выборку', sid)
        project.entries[-1].done = True
        fresh = start(review)
        self.assertFalse(fresh.ideas)
        self.assertNotIn('Проверить выборку', report(fresh, review))
        with patch.object(socket.socket, 'connect', side_effect=AssertionError('network')):
            loaded, replay = restore(project.export())
        self.assertEqual(loaded, project)
        self.assertEqual(review, replay)
        self.assertIn('Проверить выборку', report(loaded, replay))
        self.assertIn('CC BY 4.0', report(loaded, replay))
        self.assertIn(review.findings[sid].source.url, bibliography(review, [sid]))
        for changes in ({'selected': ['unknown']}, {'selected': [sid, sid]},
                        {'collection': 'old'}, {'access_code': 'unexpected'}, {'entries': [{'text': 1}]}):
            with self.assertRaises(ValueError):
                restore(json.dumps(project.model_dump() | changes).encode())

    def test_original_collection_still_supports_hypotheses(self):
        review = research(Request(question='Три стратегии?', query='RocketQA technical contributions',
                                  deep=True, scope='acl'))
        self.assertTrue(all(s.startswith('acl:') for s in review.ids))
        finding = review.findings[review.ids[0]]
        self.assertIn('negatives', finding.excerpt.text)
        self.assertTrue(any('Recall@20' in idea.prediction for idea in propose(finding)))


try:
    from streamlit.testing.v1 import AppTest
except ImportError:
    AppTest = None


@unittest.skipIf(AppTest is None, 'Requires demo dependencies')
class WorkspaceTests(unittest.TestCase):
    def test_research_journal_and_project_switch(self):
        app = AppTest.from_file(str(ROOT / 'web/app.py'), default_timeout=30).run()
        def click(label):
            next(b for b in app.button if b.label == label).click().run()
            self.assertFalse(app.exception)
        click('Сегментация видео')
        click('Deep Research')
        click('Сгенерировать гипотезы')
        click('Сгенерировать гипотезы')
        first = app.session_state.studies[0][0]
        self.assertEqual(len(first.ideas), 2)
        app.text_area(key='journal-text').input('Проверить видео')
        click('Добавить запись')
        self.assertEqual(first.entries[-1].text, 'Проверить видео')
        click('Сохранить фрагмент в журнал')
        self.assertIn('chars:', first.entries[-1].text)
        click('Стратегии RocketQA')
        click('Найти статьи')
        self.assertEqual(app.session_state.active, 1)
        self.assertFalse(app.session_state.studies[1][0].ideas)
        app.selectbox(key='picker').set_value(0).run()
        self.assertFalse(app.exception)
        self.assertEqual(app.session_state.active, 0)
        self.assertEqual(app.multiselect[0].value, first.selected)
        self.assertTrue(any('Проверить видео' in t.value for t in app.text))
