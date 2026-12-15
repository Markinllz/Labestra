"""Portable Langfuse dashboard v1. This module never writes to a remote project."""

from dataset_tools.kt4 import VARIANTS
from dataset_tools.validation import check, text


def dashboard(experiment_id, splits=('visible', 'holdout'), sessions=None):
    """Prefer session IDs from the actual cohort. Tags are the pre-run template."""
    text(experiment_id, 'experiment_id')
    widgets = []
    y = 0
    used = set()
    for split in splits:
        for variant in VARIANTS:
            if sessions is not None:
                ids = sessions.get((split, variant), set())
                if not ids:
                    continue
                for session_id in ids:
                    text(session_id, 'session_id')
                check(not used.intersection(ids), 'session spans multiple cohorts')
                used.update(ids)
                scope = {'column': 'sessionId', 'type': 'stringOptions',
                         'operator': 'any of', 'value': sorted(ids)}
            else:
                scope = {'column': 'tags', 'type': 'arrayOptions', 'operator': 'all of',
                         'value': [experiment_id, 'mode:live', f'split:{split}', f'variant:{variant}']}
            metrics = [('Запуски', 'count', 'count'), ('E2E P50', 'latency', 'p50'),
                       ('E2E P95', 'latency', 'p95')]
            if variant == 'system':
                metrics.extend([('TTFT P50', 'timeToFirstToken', 'p50'),
                                ('TTFT P95', 'timeToFirstToken', 'p95')])
            for i, (name, measure, agg) in enumerate(metrics):
                generation = measure == 'timeToFirstToken'
                filters = [scope]
                if generation:
                    filters.append({'column': 'type', 'type': 'stringOptions',
                                    'operator': 'any of', 'value': ['GENERATION']})
                widget = {'$langfuseWidget': True, 'version': 1, 'minVersion': 1,
                          'name': f'{split} · {variant} · {name}',
                          'description': 'Labestra KT4 · ' + experiment_id,
                          'view': 'observations' if generation else 'traces',
                          'dimensions': [], 'metrics': [{'measure': measure, 'agg': agg}],
                          'filters': filters, 'chartType': 'NUMBER', 'chartConfig': {'type': 'NUMBER'}}
                width = 6 if generation else 4
                widgets.append({'type': 'widget', 'x': (i % 3) * width, 'y': y + i // 3 * 4,
                                'x_size': width, 'y_size': 4, 'widget': widget})
            y += 8 if variant == 'system' else 4
    return {'$langfuseDashboard': True, 'version': 1, 'name': f'Labestra · {experiment_id}',
            'description': 'Live · все повторы. Полный расчёт SLI и знаменатели в dashboard.html.',
            'filters': [], 'widgets': widgets}
