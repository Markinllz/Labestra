"""KT4 offline metrics. No client initialization, model calls or access to gold."""

from collections import Counter, defaultdict
from collections.abc import Mapping
from decimal import Decimal
import math
from statistics import mean

from dataset_tools.validation import check, text, unique
from labestra.evaluate import distribution, fraction

DEPTH = 20
REFUSALS = {'outside_scope', 'insufficient_evidence', 'empty_search'}
FAILURES = {'failed', 'budget_exceeded', 'cancelled'}


def retrieval_by_query(qrels, rankings):
    """Binary relevance. Use the same tie order as LocalSearch (ascending source ID).

    Positive-gold queries define the population, including those absent from the run.
    Preserve the final order using strictly decreasing surrogate scores: providers
    need not agree about ties. P@k uses the actual returned depth capped at 20.
    """
    import ir_measures as ir

    labels, run, depths = {}, {}, {}
    for qid, judgments in qrels.items():
        text(qid, 'query_id')
        for doc, value in judgments.items():
            text(doc, 'source_id')
            check(type(value) is int and value >= 0, 'invalid relevance')
        if not any(judgments.values()):
            continue
        scores = rankings.get(qid, {})
        for doc, score in scores.items():
            text(doc, 'source_id')
            check(type(score) in (float, int) and math.isfinite(score), 'invalid ranking score')
        docs = sorted(scores, key=lambda doc: (-scores[doc], doc))[:DEPTH]
        labels[qid] = dict(judgments)
        run[qid] = {doc: float(DEPTH - i) for i, doc in enumerate(docs)}
        depths[qid] = len(docs)
    if not labels:
        return {}
    measures = {ir.R @ DEPTH, ir.P @ DEPTH} | {ir.P @ k for k in depths.values() if k}
    values = {(m.query_id, m.measure): m.value for m in ir.iter_calc(list(measures), labels, run)}
    return {q: {'k': k, 'recall_at_20': values[q, ir.R @ DEPTH],
                'precision_at_k': values[q, ir.P @ k] if k else 0.,
                'precision_at_20': values[q, ir.P @ DEPTH]}
            for q, k in depths.items()}


def retrieval_metrics(qrels: Mapping[str, Mapping[str, int]],
                      rankings: Mapping[str, Mapping[str, float]]) -> dict[str, float | int | None]:
    """Macro averages over eligible queries. An empty population has no mean."""
    scores = retrieval_by_query(qrels, rankings)
    return {'queries': len(scores), 'empty_gold': len(qrels) - len(scores),
            'empty_rankings': sum(v['k'] == 0 for v in scores.values()),
            **{name: mean(v[name] for v in scores.values()) if scores else None
               for name in ('recall_at_20', 'precision_at_k', 'precision_at_20')}}


def search_scores(records):
    """Use run_id as the query key, so repeats and extra attempts cannot collide."""
    qrels, rankings = {}, {}
    for item in records:
        if item['gold']['expected_action'] != 'search':
            continue
        rid, gold = item['run_id'], item['gold']
        docs = item['result']['retrieved_source_ids']
        check(unique(docs, 'ranking') <= set(gold['candidate_source_ids']), 'non-canonical source ID')
        check(rid not in qrels, 'duplicate search run')
        qrels[rid] = {doc: 1 for doc in gold['relevant_source_ids']}
        rankings[rid] = {doc: -i for i, doc in enumerate(docs)}
    return retrieval_by_query(qrels, rankings)


def action(row, phase):
    if row['status'] in FAILURES:
        return 'failed'
    if row['status'] == 'needs_clarification':
        return 'clarify'
    if row['stop_reason'] == 'outside_scope':
        return 'refuse'
    if row['stop_reason'] in REFUSALS:
        return 'insufficient_evidence'
    if phase == 'J1' and row['stop_reason'] == 'corpus_selected':
        return 'search'
    if phase == 'J2' and row['stop_reason'] == 'draft_ready':
        return 'answer'
    return 'unknown'


def _number(value, name):
    check(type(value) in (int, float) and math.isfinite(value) and value >= 0, f'invalid {name}')
    return value


def live_metrics(rows):
    """One homogeneous group of live traces, after split/variant filtering."""
    times, waits, active, ttft = [], [], [], []
    costs = defaultdict(list)
    calls_without_ttft = 0
    tokens_in, tokens_out = [], []
    for row in rows:
        check(row['mode'] == 'live', 'live observations only')
        check(row['status'] in FAILURES | {'completed', 'needs_clarification'}, 'unknown status')
        text(row['stop_reason'], 'stop_reason')
        for key in ('steps', 'tool_attempts', 'tool_errors'):
            check(type(row[key]) is int and row[key] >= 0, f'invalid {key}')
        check(row['tool_errors'] <= row['tool_attempts'], 'more errors than attempts')
        for key in ('usage_complete', 'escalated'):
            check(type(row[key]) is bool, f'invalid {key}')
        elapsed = _number(row['e2e_seconds'], 'e2e_seconds')
        times.append(elapsed)
        wait = row['human_wait_seconds']
        if wait is not None:
            check(_number(wait, 'human_wait_seconds') <= elapsed, 'wait exceeds e2e')
            waits.append(wait)
            active.append(elapsed - wait)
        # A scalar is one observation. Arrays preserve multiple generations per trace.
        values = row['ttft_seconds']
        if row['variant'] == 'baseline':
            check(values is None or values == [], 'baseline does not call an LLM')
        else:
            for value in values if isinstance(values, list) else [values]:
                if value is None:
                    calls_without_ttft += 1
                else:
                    ttft.append(_number(value, 'ttft_seconds'))
        if row['usage_complete']:
            for key, counts in [('input_tokens', tokens_in), ('output_tokens', tokens_out)]:
                check(type(row[key]) is int and row[key] >= 0, f'invalid {key}')
                counts.append(row[key])
        if row['cost'] is not None:
            text(row['currency'], 'currency')
            _number(row['cost'], 'cost')
            if row['usage_complete']:
                costs[row['currency']].append(Decimal(str(row['cost'])))

    n = len(rows)
    statuses = Counter(r['status'] for r in rows)
    steps = [r['steps'] for r in rows]
    return {
        'runs': n, 'statuses': dict(statuses),
        'completed': fraction(statuses['completed'], n),
        'refusal': fraction(sum(r['status'] == 'completed' and r['stop_reason'] in REFUSALS
                                for r in rows), n),
        'clarification': fraction(statuses['needs_clarification'], n),
        'escalation': fraction(sum(r['escalated'] for r in rows), n),
        'tool_error': fraction(sum(r['tool_errors'] for r in rows), sum(r['tool_attempts'] for r in rows)),
        'ttft_seconds': distribution(ttft), 'missing_ttft': calls_without_ttft,
        'e2e_seconds': distribution(times), 'human_wait_seconds': distribution(waits),
        'nonhuman_seconds': distribution(active),
        'steps': {**distribution(steps), 'mean': mean(steps) if steps else None},
        'usage_unknown': n - len(tokens_in),
        'input_tokens': sum(tokens_in) if tokens_in else None,
        'output_tokens': sum(tokens_out) if tokens_out else None,
        'cost_unknown': n - sum(map(len, costs.values())),
        'costs': {code: {'n': len(values), 'subtotal': float(sum(values)),
                         'per_task': float(mean(values))}
                  for code, values in sorted(costs.items())},
    }


QUALITY = ('recall_at_20', 'precision_at_k', 'action_correct', 'claim_correctness',
           'gold_coverage', 'evidence_entailment', 'accepted')


def summarize(rows, scores):
    """Use exactly the same run set for telemetry and available quality labels."""
    result = live_metrics(rows)
    items = [scores.get(r['run_id'], {}) for r in rows]
    result['empty_gold'] = sum(bool(x.get('empty_gold')) for x in items)
    result['empty_rankings'] = sum(x.get('k') == 0 for x in items)
    result['quality'] = {}
    for key in QUALITY:
        values = [item[key] for item in items if key in item]
        result['quality'][key] = fraction(sum(values), len(values))
    return result


def repeat_spread(groups):
    """Range of the repeat estimates, with no imputation of missing repeats."""
    values = defaultdict(list)
    for group in groups:
        for key in ('refusal', 'clarification', 'escalation', 'tool_error', 'completed'):
            values[key].append(group[key]['value'])
        for key, result in group['quality'].items():
            values[key].append(result['value'])
        for key in ('ttft_seconds', 'e2e_seconds', 'human_wait_seconds', 'nonhuman_seconds', 'steps'):
            for stat in ('mean' if key == 'steps' else 'median', 'p95'):
                values[f'{key}.{stat}'].append(group[key][stat])
        for currency, data in group['costs'].items():
            values[f'per_task.{currency}'].append(data['per_task'])
    spread = {}
    for key, all_values in values.items():
        known = [v for v in all_values if v is not None]
        spread[key] = {'n': len(known), 'min': min(known, default=None), 'max': max(known, default=None)}
    return spread


def failure_reason(row, scores):
    """Prioritize observed problems. A refusal on an unanswerable task may be correct."""
    if row['status'] in FAILURES:
        return 0, row['stop_reason']
    if scores.get('action_correct') is False:
        return 1, 'Действие расходится с эталоном'
    if scores.get('evidence_entailment', 1) < 1:
        return 2, 'Проверяющий отклонил связь с источником'
    if scores.get('accepted') == 0:
        return 3, 'Проверяющий отклонил ответ'
    if scores.get('recall_at_20', 1) < 1:
        return 4, 'Пропущен релевантный источник'
    if row['tool_errors']:
        return 5, 'Ошибка инструмента'
    if row['e2e_seconds'] > 300:
        return 6, 'Время задания больше 300 с'
    return None
