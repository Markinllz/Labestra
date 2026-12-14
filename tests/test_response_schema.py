"""KT4 schema and KT3 compatibility checks; synthetic data, no model calls."""

from copy import deepcopy
import json
import unittest

from pydantic import ValidationError

from labestra.kt4.response_schema import (
    AnswerResponse, PlanResponse, parse_answer, parse_plan, validate_answer,
)
from labestra.schemas import Fragment
from labestra.workflow import strict_json, validate_draft


class ResponseSchemaTests(unittest.TestCase):
    def setUp(self):
        self.fragments = [Fragment('f1', 's1', 'Source text', 'p1', 'test-hash')]
        self.value = {
            'answer': 'Ответ по источнику.',
            'claims': [{'claim_id': 'c1', 'text': 'Утверждение.',
                        'evidence': [{'fragment_id': 'f1', 'relation': 'supports'}]}],
            'limitations': [], 'evidence_status': 'sufficient',
        }

    def test_roundtrip_and_existing_dataclasses(self):
        result = parse_answer(json.dumps(self.value, ensure_ascii=False), self.fragments)
        self.assertEqual(result.model_dump(), self.value)
        self.assertEqual(result.to_claims(), validate_draft(self.value, self.fragments))

    def test_j1_actions_preserve_text(self):
        for action in ('plan', 'clarify', 'refuse'):
            with self.subTest(action=action):
                value = {'action': action, 'text': '  План\n'}
                self.assertEqual(parse_plan(json.dumps(value)).model_dump(), value)

    def test_invalid_j1_schema(self):
        for value in ({'action': 'answer', 'text': 'x'}, {'action': 'plan'},
                      {'action': 'plan', 'text': ' \t'},
                      {'action': 'plan', 'text': 42},
                      {'action': 'plan', 'text': 'x', 'answer': 'extra'}):
            with self.subTest(value=value), self.assertRaises(ValidationError):
                parse_plan(json.dumps(value))

    def test_j1_and_j2_are_distinct(self):
        with self.assertRaises(ValidationError):
            parse_plan(json.dumps(self.value))
        with self.assertRaises(ValidationError):
            parse_answer('{"action":"plan","text":"x"}', self.fragments)

    def test_all_relations_and_shared_evidence_across_claims(self):
        for i, relation in enumerate(('contradicts', 'uncertain'), start=2):
            claim = deepcopy(self.value['claims'][0])
            claim['claim_id'] = f'c{i}'
            claim['evidence'][0]['relation'] = relation
            self.value['claims'].append(claim)
        result = validate_answer(self.value, self.fragments)
        self.assertEqual(result.to_claims(), validate_draft(self.value, self.fragments))

    def test_insufficient_evidence_with_or_without_claims(self):
        self.value.update(evidence_status='insufficient_evidence', limitations=['Нет сравнения.'])
        for claims in (self.value['claims'], []):
            self.value['claims'] = claims
            with self.subTest(claims=claims):
                result = validate_answer(self.value, self.fragments)
                self.assertEqual(result.to_claims(), validate_draft(self.value, self.fragments))

    def test_evidence_requires_actual_context(self):
        # A schema-valid ID is insufficient: it must be in the supplied context.
        AnswerResponse.model_validate(self.value)
        with self.assertRaisesRegex(ValueError, 'evidence_not_in_context'):
            parse_answer(json.dumps(self.value), [])
        self.value['claims'][0]['evidence'][0]['fragment_id'] = 'another-corpus/f1'
        with self.assertRaises(ValueError):
            validate_answer(self.value, self.fragments)

    def test_invalid_j2_matches_existing_business_rules(self):
        mutations = [
            lambda v: v.update(answer=' \n'),
            lambda v: v.update(answer=1),
            lambda v: v.update(limitations='text'),
            lambda v: v.update(limitations=[' ']),
            lambda v: v.update(limitations=[False]),
            lambda v: v.update(evidence_status='not_assessed'),
            lambda v: v.update(claims=[]),
            lambda v: v.update(evidence_status='insufficient_evidence'),
            lambda v: v.update(extra='field'),
            lambda v: v.pop('limitations'),
            lambda v: v.update(claims=None),
            lambda v: v['claims'].append(deepcopy(v['claims'][0])),
            lambda v: v['claims'][0].update(claim_id=' '),
            lambda v: v['claims'][0].update(text=''),
            lambda v: v['claims'][0].update(evidence=[]),
            lambda v: v['claims'][0].update(extra=True),
            lambda v: v['claims'][0]['evidence'].append(deepcopy(v['claims'][0]['evidence'][0])),
            lambda v: v['claims'][0]['evidence'][0].update(fragment_id='unknown'),
            lambda v: v['claims'][0]['evidence'][0].update(fragment_id=False),
            lambda v: v['claims'][0]['evidence'][0].update(relation='agrees'),
            lambda v: v['claims'][0]['evidence'][0].update(extra=1),
        ]
        for index, mutate in enumerate(mutations):
            with self.subTest(index=index):
                value = deepcopy(self.value)
                mutate(value)
                with self.assertRaises(ValueError):
                    validate_draft(value, self.fragments)
                with self.assertRaises(ValueError):
                    validate_answer(value, self.fragments)

    def test_claim_count_boundary(self):
        claim = self.value['claims'][0]
        self.value['claims'] = [dict(deepcopy(claim), claim_id=f'c{i}') for i in range(50)]
        self.assertEqual(len(validate_answer(self.value, self.fragments).claims), 50)
        self.value['claims'].append(dict(deepcopy(claim), claim_id='c50'))
        with self.assertRaises(ValidationError):
            validate_answer(self.value, self.fragments)

    def test_json_boundary_rejects_ambiguous_or_incomplete_input(self):
        invalid = [
            '[]', 'null', 'true', '"text"', '{',
            '{"action":"plan","text":"x"} trailing',
            '```json\n{"action":"plan","text":"x"}\n```',
            '{"action":"plan","text":"x","text":"x"}',
            '{"action":"plan","text":NaN}',
            '{"action":"plan","text":Infinity}',
            '{"action":"plan","text":-Infinity}',
            '{"nested":{"id":1,"id":2}}',
        ]
        for raw in invalid:
            with self.subTest(raw=raw):
                with self.assertRaises(ValueError):
                    strict_json(raw)
                with self.assertRaises(ValueError):
                    parse_plan(raw)
                with self.assertRaises(ValueError):
                    parse_answer(raw, self.fragments)

    def test_duplicate_evidence_json_key_is_not_silently_overwritten(self):
        raw = json.dumps(self.value).replace('"relation": "supports"',
                                             '"relation":"contradicts","relation":"supports"')
        with self.assertRaisesRegex(ValueError, 'duplicate_json_key'):
            parse_answer(raw, self.fragments)

    def test_whitespace_is_preserved_and_ids_are_exact(self):
        self.value['answer'] = '  Ответ\n'
        self.value['claims'][0]['text'] = '  Текст\n'
        self.assertEqual(validate_answer(self.value, self.fragments).model_dump(), self.value)
        self.value['claims'][0]['evidence'][0]['fragment_id'] = ' f1 '
        with self.assertRaisesRegex(ValueError, 'evidence_not_in_context'):
            validate_answer(self.value, self.fragments)

    def test_no_coercion_of_containers(self):
        self.value['limitations'] = ()
        with self.assertRaises(ValidationError):
            validate_answer(self.value, self.fragments)

    def test_generated_schemas_require_all_fields_and_forbid_extras(self):
        for model in (PlanResponse, AnswerResponse):
            schema = model.model_json_schema()
            for node in [schema, *schema.get('$defs', {}).values()]:
                if node.get('type') == 'object':
                    self.assertFalse(node['additionalProperties'])
                    self.assertEqual(set(node['required']), set(node['properties']))
        schema = AnswerResponse.model_json_schema()
        self.assertNotIn('evidence', schema['properties'])
        self.assertIn('evidence', schema['$defs']['ClaimResponse']['properties'])


if __name__ == '__main__':
    unittest.main()
