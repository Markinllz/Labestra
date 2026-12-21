"""Reproducible, masked J2 cards and independent ratings. No proposed labels."""

from collections import defaultdict
from html import escape
import json
import math
from pathlib import Path
from random import Random
from statistics import mean

from dataset_tools.review import agreement, packet_digest
from dataset_tools.validation import check, read_jsonl, text, unique
from labestra.runner import digest, encoded
from .artifacts import RUBRIC, VERSION
from .metrics import action


def _card(item, refs):
    case, result, gold = item['case'], item['result'], item['gold']
    allowed = refs['corpora'][case.corpus_revision_id]

    def source(link):
        fragment = refs['fragments'][link['fragment_id']]
        check(fragment.source_id in allowed, 'evidence outside task corpus')
        return {'source': fragment.source_id, 'location': fragment.location, 'text': fragment.text,
                'relation': link['relation']}

    claims = result['claims']
    unique([c['claim_id'] for c in claims], 'claims')
    for c in claims:
        unique([e['fragment_id'] for e in c['evidence']], 'evidence')
    # Never embed the RunResult, gold rationale, original claim IDs or provenance.
    return {'question': case.question, 'answer': result['answer'], 'limits': result['limitations'],
            'claims': [{'text': c['text'], 'links': [source(e) for e in c['evidence']]} for c in claims],
            'required': [{'text': c['text'], 'conditions': c['conditions'],
                          'links': [source(e) for e in c['evidence']]} for c in gold['required_claims']],
            'scope': gold['limitations'], 'answerable': gold['expected_action'] == 'answer'}


def packet(records, refs, reviewers):
    """Sample before labels. Keep identities and the assignment key out of both forms."""
    check(len(reviewers) == 2, 'two reviewers required')
    for name in reviewers:
        text(name, 'reviewer')
    names = {name.strip().casefold() for name in reviewers}
    blocked = {'assistant', 'codex'} | {r['participant'].strip().casefold() for r in records}
    check(len(names) == 2 and not names & blocked, 'independent human reviewers required')
    rng = Random(refs['seed'])
    items = sorted((r for r in records if r['case'].phase == 'J2'), key=lambda r: r['run_id'])
    check(items, 'no J2 answers to review')
    unique([r['run_id'] for r in items], 'review runs')
    rng.shuffle(items)
    cards, key, groups = [], {}, defaultdict(list)
    for i, item in enumerate(items, 1):
        cid = f'C{i:03d}'
        cards.append({'id': cid, **_card(item, refs)})
        key[cid] = {k: item[k] for k in ('run_id', 'split', 'case_id', 'variant', 'repeat_index')}
        groups[item['split'], item['variant'], item['repeat_index']].append(cid)
    sample = [cid for group in groups.values() for cid in rng.sample(group, math.ceil(len(group) / 4))]
    rng.shuffle(sample)
    private = {'mapping': key, 'secondary': sample, 'seed': refs['seed'], 'reviewers': list(reviewers),
               'rubric_sha256': digest(RUBRIC), 'version': VERSION, 'cards_sha256': packet_digest(cards)}
    private['packet_sha256'] = packet_digest(private)
    return private, cards


def form(cards, fingerprint, reviewer, preview=False):
    data = {'cards': cards, 'packet_sha256': fingerprint, 'reviewer': reviewer, 'preview': preview}
    payload = json.dumps(data, ensure_ascii=False).replace('<', r'\u003c')
    template = Path(__file__).with_name('review.html').read_text(encoding='utf-8')
    return template.replace('<!--RUBRIC-->', escape(RUBRIC.read_text(encoding='utf-8'))).replace(
        '<!--DATA-->', payload)


def write_forms(output, key, cards):
    by_id = {c['id']: c for c in cards}
    (output / 'private-key.json').write_text(encoded(key), encoding='utf-8')
    for role, name, subset in zip(('primary', 'secondary'), key['reviewers'],
                                  (cards, [by_id[i] for i in key['secondary']])):
        (output / f'{role}.html').write_text(form(subset, key['packet_sha256'], name), encoding='utf-8')


def _units(card):
    fields = {f'claim.{i}': 'claim_correctness' for i in range(len(card['claims']))}
    fields.update({f'link.{i}.{j}': 'evidence_entailment' for i, c in enumerate(card['claims'])
                   for j in range(len(c['links']))})
    if card['answerable']:
        fields.update({f'gold.{i}': 'gold_coverage' for i in range(len(card['required']))})
        fields['accepted'] = 'accepted'
    return fields


def _read_assessments(path, key, subset, reviewer):
    labels = {}
    for row in read_jsonl(path):
        cid = row['card_id']
        check(cid in subset and cid not in labels, 'unknown or duplicate card')
        check(row['packet_sha256'] == key['packet_sha256'] and row['reviewer_id'] == reviewer,
              'wrong reviewer or packet')
        text(row['rationale'], 'rationale')
        fields = _units(subset[cid])
        values = row['labels']
        check(type(values) is dict and values.keys() == fields.keys()
              and all(type(v) is bool for v in values.values()), 'complete binary labels required')
        claims = subset[cid]['claims']
        if not claims:
            check(not any(values.values()), 'no claims to cover the required conclusions')
        if values.get('accepted'):
            check(all(values.values()) and all(c['links'] for c in claims), 'inconsistent acceptance')
        labels[cid] = row
    check(labels.keys() == subset.keys(), 'incomplete review')
    return labels


def assess(records, refs, key, primary, secondary):
    """Rebuild the assignment from the current inputs before accepting either file."""
    original, cards = packet(records, refs, key['reviewers'])
    check(original == key, 'review source or assignment changed')
    by_id = {c['id']: c for c in cards}
    sample = {cid: by_id[cid] for cid in key['secondary']}
    first = _read_assessments(primary, key, by_id, key['reviewers'][0])
    second = _read_assessments(secondary, key, sample, key['reviewers'][1])
    runs = {r['run_id']: r['result'] for r in records}
    scores, objects = {}, []
    for cid, card in by_id.items():
        rid = key['mapping'][cid]['run_id']
        grouped = defaultdict(list)
        for unit, kind in _units(card).items():
            grouped[kind].append(first[cid]['labels'][unit])
            if cid in sample:
                objects.append({'case_id': cid, 'object_id': unit, 'kind': kind,
                                'label_options': ['yes', 'no']})
        for labels in (first, second):
            if cid in labels and labels[cid]['labels'].get('accepted'):
                check(action(runs[rid], 'J2') == 'answer', 'cannot accept refusal or failed run')
        scores[rid] = {kind: mean(values) for kind, values in grouped.items()}

    # Reuse the project's Cohen kappa and disagreement audit on the shared objects.
    shared = {'objects': objects, 'rubric_version': VERSION, 'packet_sha256': packet_digest(objects)}

    def annotations(file):
        for obj in objects:
            row = file[obj['case_id']]
            yield {'annotator_id': row['reviewer_id'], 'case_id': row['card_id'],
                   'object_id': obj['object_id'], 'kind': obj['kind'], 'rationale': row['rationale'],
                   'label': 'yes' if row['labels'][obj['object_id']] else 'no',
                   'rubric_version': VERSION, 'packet_sha256': shared['packet_sha256']}

    result = agreement(shared, list(annotations(first)), list(annotations(second))) if objects else None
    return scores, {'primary_sha256': digest(primary), 'secondary_sha256': digest(secondary),
                    'packet_sha256': key['packet_sha256'], 'cards': len(cards),
                    'double_reviewed': len(sample), 'agreement': result}
