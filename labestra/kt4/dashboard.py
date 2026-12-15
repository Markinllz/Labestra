"""Reproduce the KT3 IR comparison or build a local report from a Langfuse export."""

import argparse
from collections import defaultdict
from html import escape
from pathlib import Path
from urllib.parse import quote, urlsplit

from dataset_tools.kt4 import REPEATS, VARIANTS
from dataset_tools.validation import check, read_json
from labestra.runner import digest, encoded
from .artifacts import RUBRIC, VERSION, kt3_comparison, observations, quality, references, sessions
from .langfuse_dashboard import dashboard as langfuse_dashboard
from .metrics import failure_reason, repeat_spread, summarize
from .review import assess, form, packet, write_forms


def build(rows, accounting, scores, review=None, project_url=None):
    if project_url:
        url = urlsplit(project_url)
        check(url.scheme in ('http', 'https') and url.hostname and not url.username
              and not url.password and not url.query and not url.fragment, 'invalid Langfuse project URL')
    groups = {}
    for split in accounting['by_split']:
        groups[split] = {}
        for variant in VARIANTS:
            data = [r for r in rows if r['split'] == split and r['variant'] == variant]
            repeats = [summarize([r for r in data if r['repeat_index'] == i], scores) for i in REPEATS]
            groups[split][variant] = {'all': summarize(data, scores), 'repeats': repeats,
                                      'spread': repeat_spread(repeats)}
    traces, issues = [], []
    for row in rows:
        item = {k: row[k] for k in ('trace_id', 'run_id', 'case_id', 'split', 'variant', 'repeat_index',
                                    'status', 'stop_reason', 'tool_errors', 'e2e_seconds')}
        if project_url:
            item['url'] = project_url.rstrip('/') + '/traces/' + quote(row['trace_id'], safe='')
        labels = scores.get(row['run_id'], {})
        traces.append({**item, 'quality': labels})
        reason = failure_reason(row, labels)
        if reason:
            issues.append((reason[0], row['run_id'], {**item, 'reason': reason[1]}))
    candidates = {}
    for _, _, item in sorted(issues):
        candidates.setdefault((item['split'], item['case_id']), item)
        if len(candidates) == 3:
            break
    return {'rubric_version': VERSION, 'rubric_sha256': digest(RUBRIC), 'coverage': accounting,
            'groups': groups, 'review': review, 'candidates': list(candidates.values()), 'traces': traces}


def fmt(value):
    return '—' if value is None else f'{value:.5g}'.replace('.', ',')


def pct(value):
    return '—' if value is None else f'{value:.2%}'.replace('.', ',')


def rate(data):
    return f"{pct(data['value'])} <small>{fmt(data['numerator'])}/{data['denominator']}</small>"


def table(head, body):
    titles = ''.join(f'<th>{title}</th>' for title in head)
    rows = ''.join('<tr>' + ''.join(f'<td>{val}</td>' for val in row) + '</tr>' for row in body)
    return f'<div class="scroll"><table><thead><tr>{titles}</tr></thead><tbody>{rows}</tbody></table></div>'


def page(title, intro, content):
    css = Path(__file__).with_name('dashboard.css').read_text(encoding='utf-8')
    return f"""<!doctype html><html lang="ru"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>{title} · Labestra</title>
<style>{css}</style><main><header><b>LABESTRA</b> &nbsp; / &nbsp; Оценка качества
<h1>{title}</h1>{intro}</header>{content}</main></html>"""


def comparison_page(report):
    body = []
    for variant, data in report.items():
        for key, title in [('recall_at_20', 'Recall@20'), ('precision_at_k', 'Precision@k')]:
            metric = data[key]
            body.append([variant, title, pct(metric['saved']), pct(metric['value']),
                         fmt(100 * metric['delta']), f"{metric['saved_n']} / {data['n']}",
                         len(metric['different_queries'])])
    content = '<section><h2>Проверка по сохранённым отчётам</h2>'
    content += table(['Вариант', 'Метрика', 'КТ3', 'ir_measures', 'Δ, п. п.', 'N до / после',
                      'Различий по запросам'], body)
    content += '</section><section><h2>Как глубина выдачи влияет на точность</h2>'
    content += table(['Вариант', 'Precision@k', 'Precision@20', 'Выдачи короче 20'],
                     [[v, pct(d['precision_at_k']['value']), pct(d['precision_at_20']),
                       f"{sum(x['k'] < 20 for x in d['queries'].values())} / {d['n']}"]
                      for v, d in report.items()])
    content += """<p>Для каждого поискового J1 берём до 20 первых статей. При короткой выдаче
    Precision@k делит число попаданий на фактическую длину. Precision@20 всегда делит на 20.
    Усредняем по запросам с положительным эталоном, пустая выдача даёт ноль.
    Архив хранит порядок статей. При одинаковых оценках поиска первым идёт меньший source ID.</p></section>"""
    for variant, data in report.items():
        content += f'<details><summary>{variant} · отдельные запросы</summary>'
        content += table(['J1', 'k', 'Recall@20', 'Precision@k', 'Precision@20'],
                         [[escape(q), r['k'], pct(r['recall_at_20']), pct(r['precision_at_k']),
                           pct(r['precision_at_20'])] for q, r in data['queries'].items()]) + '</details>'
    return page('Сверка поиска КТ3', '<p>Visible · архивы baseline и system v2 · без повторного запуска модели</p>', content)


RATES = {'completed': 'Завершено', 'refusal': 'Отказ', 'clarification': 'Уточнение',
         'escalation': 'Эскалация', 'tool_error': 'Ошибки / попытки инструментов'}
QUALITY = {'recall_at_20': 'Recall@20', 'precision_at_k': 'Precision@k',
           'action_correct': 'Правильное действие', 'claim_correctness': 'Корректность утверждений',
           'gold_coverage': 'Покрытие выводов', 'evidence_entailment': 'Обоснованность связей',
           'accepted': 'Принятие'}
TIMES = {'ttft_seconds': 'TTFT, с', 'e2e_seconds': 'Весь запрос, с',
         'human_wait_seconds': 'Ожидание человека, с', 'nonhuman_seconds': 'Без ожидания, с',
         'steps': 'Шаги'}


def _values(group):
    result = {'Запуски': group['runs'],
              'Сбой / лимит / отмена': ' / '.join(str(group['statuses'].get(k, 0))
                  for k in ('failed', 'budget_exceeded', 'cancelled'))}
    for key, name in TIMES.items():
        dist = group[key]
        first = 'mean' if key == 'steps' else 'median'
        result[name] = f"{fmt(dist[first])} / {fmt(dist['p95'])} <small>n={dist['n']}</small>"
    result['TTFT без замера'] = group['missing_ttft']
    result.update({title: rate(group[k]) for k, title in RATES.items()})
    result['Токены вход / выход'] = ' / '.join(str(group[k]) if group[k] is not None else '—'
                                            for k in ('input_tokens', 'output_tokens'))
    result['Неизвестны токены / цена'] = f"{group['usage_unknown']} / {group['cost_unknown']}"
    result['Цена за задание · сумма известных'] = '<br>'.join(
        f"{fmt(v['per_task'])} · {fmt(v['subtotal'])} {escape(code)} <small>n={v['n']}</small>"
        for code, v in group['costs'].items()) or '—'
    result.update({title: rate(group['quality'][k]) for k, title in QUALITY.items()})
    result['Пустой эталон / выдача J1'] = f"{group['empty_gold']} / {group['empty_rankings']}"
    return result


def _comparison(headings, groups):
    columns = [_values(group) for group in groups]
    return table(['Показатель', *headings], [[k, *(c[k] for c in columns)] for k in columns[0]])


def _ranges(groups):
    def limits(data, key):
        d = data.get(key)
        if not d or not d['n']:
            return '—'
        display = pct if key in RATES or key in QUALITY else fmt
        return f"{display(d['min'])} – {display(d['max'])} <small>n={d['n']}</small>"

    columns = [groups[v]['spread'] for v in VARIANTS]
    names = {**RATES, **QUALITY}
    for key, title in TIMES.items():
        names[key + ('.mean' if key == 'steps' else '.median')] = title + (' · среднее' if key == 'steps' else ' · P50')
        names[key + '.p95'] = title + ' · P95'
    for k in sorted(set().union(*columns)):
        if k.startswith('per_task.'):
            names[k] = 'Цена за задание · ' + escape(k.split('.', 1)[1])
    return table(['Минимум – максимум', *VARIANTS], [[v, *(limits(c, k) for c in columns)] for k, v in names.items()])


def _traces(rows):
    body = []
    for row in rows:
        trace = escape(row['trace_id'])
        if 'url' in row:
            trace = f'<a href="{escape(row["url"])}">{trace}</a>'
        body.append([escape(row['case_id']), row['variant'], row['repeat_index'],
                     escape(row.get('reason', row['stop_reason'])), trace])
    return table(['Задание', 'Вариант', 'Повтор', 'Сигнал', 'Langfuse trace ID'], body)


def dashboard_page(report):
    counts = report['coverage']
    intro = f"""<p>Langfuse · live · все попытки · без dev, fixture и replay</p>
    <div class="stats"><span>Учтено по плану<b>{counts['unique_slots']} / {counts['expected']}</b></span>
    <span>Пропуски<b>{counts['missing']}</b></span><span>Сверх плана<b>{counts['extra_attempts']}</b></span>
    <span>Неизвестный расход<b>{counts['usage_unknown']}</b></span></div>"""
    content = """<p>Время показано как P50 / P95, шаги как среднее / P95. TTFT измерен по вызовам модели.
    Весь запрос включает ожидание человека. Рядом с долей стоят числитель и знаменатель.
    Для среднего по заданиям числитель равен сумме их индивидуальных долей. Прочерк означает отсутствие оценки.
    Ориентиры проекта — P95 задания до 300 с, принятие от 70%.</p>"""
    if not report['review']:
        content += '<p class="notice">Независимые оценки J2 пока не загружены.</p>'
    for split, groups in report['groups'].items():
        c = counts['by_split'][split]
        content += f"<section><h2>{split} <small>{c['recorded']} запусков · {c['expected']} по плану</small></h2>"
        content += _comparison(VARIANTS, [groups[v]['all'] for v in VARIANTS])
        for v in VARIANTS:
            content += f'<details><summary>{v} · по повторам</summary>'
            content += _comparison([f'№ {i}' for i in REPEATS], groups[v]['repeats']) + '</details>'
        content += '<details><summary>Разброс по повторам</summary>' + _ranges(groups) + '</details></section>'
    review = report['review']
    if review and review['agreement']:
        content += f"<section><h2>Согласие до разбора споров <small>{review['double_reviewed']} / {review['cards']} карточек</small></h2>"
        content += table(['Критерий', 'Совпадения', 'Согласие', 'κ Коэна'],
                         [[QUALITY[k], f"{d['matched']}/{d['total']}", pct(d['agreement']), fmt(d['cohen_kappa'])]
                          for k, d in review['agreement']['by_kind'].items()]) + '</section>'
    content += '<section><h2>Кандидаты на разбор</h2>'
    content += _traces(report['candidates']) if report['candidates'] else '<p>Нет подтверждённых сигналов.</p>'
    content += '</section><details><summary>Все запуски и трейсы</summary>' + _traces(report['traces']) + '</details>'
    return page('КТ4 · качество и выполнение', intro, content)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    template = commands.add_parser('langfuse', help='generate pre-run dashboard import using trace tags')
    template.add_argument('--experiment-id', required=True)
    template.add_argument('--output', type=Path, required=True)
    for name in ('kt3', 'packet', 'report'):
        cmd = commands.add_parser(name)
        cmd.add_argument('--output', type=Path, required=True, help='new local directory')
        if name != 'kt3':
            cmd.add_argument('--live-export', type=Path, required=True, help='one Langfuse JSONL row per run')
            cmd.add_argument('--sessions', type=Path, required=name == 'packet')
            cmd.add_argument('--private', type=Path, help='explicit maintainer-only directory')
            cmd.add_argument('--experiment', type=Path, help='frozen experiment, required for holdout')
        if name == 'packet':
            cmd.add_argument('--reviewers', nargs=2, required=True, metavar=('PRIMARY', 'SECONDARY'))
        if name == 'report':
            cmd.add_argument('--project-url', help='Langfuse UI URL ending in /project/<id>')
            cmd.add_argument('--ratings', nargs=3, type=Path, metavar=('KEY', 'PRIMARY', 'SECONDARY'))
    args = parser.parse_args()
    out = args.output
    try:
        check(not out.exists(), 'output already exists')
        if args.command == 'langfuse':
            files = {'langfuse.json': encoded(langfuse_dashboard(args.experiment_id))}
        elif args.command == 'kt3':
            refs = references()
            comparison, records = kt3_comparison(refs)
            key, cards = packet(records, refs, ('preview-1', 'preview-2'))
            files = {'kt3.json': encoded(comparison), 'kt3.html': comparison_page(comparison),
                     'preview.html': form(cards, key['packet_sha256'], '', preview=True)}
        else:
            refs = references(args.private, args.experiment)
            rows, counts = observations(args.live_export, refs)
            records = sessions(args.sessions, rows, refs) if args.sessions else []
            if args.command == 'packet':
                key, cards = packet(records, refs, args.reviewers)
                out.mkdir(parents=True)
                write_forms(out, key, cards)
                print(out)
                return
            ratings, review = {}, None
            if args.ratings:
                check(records, 'ratings require matching sessions')
                key, primary, secondary = args.ratings
                ratings, review = assess(records, refs, read_json(key), primary, secondary)
            report = build(rows, counts, quality(records, ratings), review, args.project_url)
            files = {'report.json': encoded(report), 'dashboard.html': dashboard_page(report)}
            sources = records or rows
            if sources and all(item.get('session_id') for item in sources):
                ids = defaultdict(set)
                for item in sources:
                    ids[item['split'], item['variant']].add(item['session_id'])
                native = langfuse_dashboard(counts['experiment_id'] or 'KT4', counts['by_split'], ids)
                files['langfuse.json'] = encoded(native)
        out.mkdir(parents=True)
        for name, body in files.items():
            (out / name).write_text(body, encoding='utf-8')
        print(out)
    except (OSError, KeyError, TypeError, ValueError, AttributeError) as exc:
        if getattr(args, 'private', None):
            parser.exit(2, 'Check private package, freeze, export and reviews locally.\n')
        parser.exit(2, f'KT4 evaluation failed: {exc}\n')


if __name__ == '__main__':
    main()
