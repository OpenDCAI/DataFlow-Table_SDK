"""Compare fixed task cohorts and complete gateway ledgers, without model calls."""

from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime
import json
import math
from pathlib import Path
import statistics


def read_lines(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines() if line.strip()]


def percentile(values: list[float], fraction: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    position = (len(ordered) - 1) * fraction
    low, high = math.floor(position), math.ceil(position)
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)


def evidence_route(record: dict, config: dict) -> str:
    return (record.get('evidence_route') or
            (record.get('hybrid_metrics') or {}).get('initial_context_route') or
            config.get('context_mode', 'adaptive'))


def describe(directory: Path) -> tuple[dict, dict[str, dict]]:
    config = json.loads((directory / 'run_config.json').read_text(encoding='utf-8'))
    history = read_lines(directory / 'records.jsonl')
    records = {row['task']: row for row in history}
    planned = set(config['tasks'])
    if records.keys() - planned:
        raise ValueError('Records outside the fixed cohort')
    events = [row for path in (directory / 'usage-ledger').glob('*.jsonl') for row in read_lines(path)]
    starts = [row for path in (directory / 'attempt-starts').glob('*.jsonl') for row in read_lines(path)]
    if any(row['task'] not in planned for row in [*events, *starts]):
        raise ValueError('API ledger contains tasks outside the fixed cohort')
    event_ids = [row['attempt_id'] for row in events]
    start_ids = [row['attempt_id'] for row in starts]
    if len(event_ids) != len(set(event_ids)) or len(start_ids) != len(set(start_ids)):
        raise ValueError('Duplicate request accounting IDs')
    if set(event_ids) - set(start_ids):
        raise ValueError('Completed requests missing write-ahead journal')
    durations = [row['elapsed_seconds'] for row in records.values()]
    totals = Counter()
    http_by_task = Counter()
    task_requests = Counter()
    task_attempt_seconds = Counter()
    for row in history:
        task_attempt_seconds[row['task']] += row['elapsed_seconds']
    initial = {}
    first_totals = Counter()
    for event in sorted(events, key=lambda row: row['time_utc']):
        usage = event.get('usage') or {}
        totals['input'] += int(usage.get('prompt_tokens') or usage.get('input_tokens') or 0)
        totals['output'] += int(usage.get('completion_tokens') or usage.get('output_tokens') or 0)
        totals['cached'] += int((usage.get('prompt_tokens_details') or {}).get('cached_tokens') or 0)
        http_by_task[event['task']] += event['elapsed_seconds']
        task_requests[event['task']] += 1
        initial.setdefault(event['task'], event)
    for event in initial.values():
        usage = event.get('usage') or {}
        first_totals['input'] += int(usage.get('prompt_tokens') or usage.get('input_tokens') or 0)
        first_totals['output'] += int(usage.get('completion_tokens') or usage.get('output_tokens') or 0)
    first = min((datetime.fromisoformat(row['time_utc']) for row in starts), default=None)
    last = max((datetime.fromisoformat(row['time_utc']).timestamp() + row['elapsed_seconds'] for row in events), default=None)
    summary = {
        'path': str(directory), 'planned': len(planned), 'completed': len(records),
        'correct': sum(row['correct'] for row in records.values()),
        'execution_success': sum(row['execution_success'] for row in records.values()),
        'accuracy': sum(row['correct'] for row in records.values()) / len(planned) if records.keys() == planned else None,
        'complete': records.keys() == planned,
        'mean_seconds': statistics.mean(durations) if durations else None,
        'task_attempts': len(history),
        'mean_all_attempt_seconds': sum(task_attempt_seconds.values()) / len(records) if records else None,
        'p50_seconds': percentile(durations, .5), 'p90_seconds': percentile(durations, .9),
        'journal_span_seconds': last - first.timestamp() if first and last else None,
        'requests': len(events), 'request_errors': sum(row.get('http_status') != 200 for row in events),
        'requests_without_usage': sum(not row.get('usage_known') for row in events),
        'unfinished_attempts': len(set(start_ids) - set(event_ids)),
        'input_tokens': totals['input'], 'output_tokens': totals['output'], 'cached_input_tokens': totals['cached'],
        'uncached_input_tokens': totals['input'] - totals['cached'],
        'first_request_input_tokens': first_totals['input'], 'first_request_output_tokens': first_totals['output'],
        'subsequent_request_input_tokens': totals['input'] - first_totals['input'],
        'subsequent_request_output_tokens': totals['output'] - first_totals['output'],
        'estimated_cost_usd': None,
        'requested_models': dict(Counter(row.get('requested_model') for row in events)),
        'reported_models': dict(Counter(row.get('reported_model') for row in events)),
        'mean_initial_message_chars': statistics.mean(row['message_chars'] for row in initial.values()) if initial else None,
        'initial_length_finishes': sum(row.get('finish_reason') == 'length' for row in initial.values()),
        'mean_http_seconds_per_task': sum(http_by_task.values()) / len(records) if records else None,
        'mean_task_minus_http_seconds': statistics.mean(
            task_attempt_seconds[key] - http_by_task[key] for key in records) if records else None,
        'routes': dict(Counter(evidence_route(row, config) for row in records.values())),
        'repairs': sum(bool((row.get('hybrid_metrics') or {}).get('escalated')) for row in records.values()),
        'repair_reasons': dict(Counter(reason for row in records.values()
            for reason in (row.get('hybrid_metrics') or {}).get('escalation_reasons', []))),
        'by_level': {level: {'tasks': sum(row['level'] == level for row in records.values()),
                            'correct': sum(row['correct'] and row['level'] == level for row in records.values())}
                     for level in ('l0', 'l1', 'l2', 'l3')},
    }
    return summary, records


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--control', type=Path, required=True)
    parser.add_argument('--routed', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--treatment-label', default='Routed')
    parser.add_argument('--title', default='Extraction Routing Comparison')
    args = parser.parse_args()
    a, ar = describe(args.control)
    b, br = describe(args.routed)
    ac = json.loads((args.control / 'run_config.json').read_text(encoding='utf-8'))
    bc = json.loads((args.routed / 'run_config.json').read_text(encoding='utf-8'))
    for key in ('tasks', 'model', 'workers', 'repair_mode', 'product_max_turns', 'gateway_host'):
        if ac[key] != bc[key]:
            raise ValueError(f'Incomparable runs: {key}')
    common = ar.keys() & br.keys()
    report = {'control': a, 'routed': b, 'treatment_label': args.treatment_label, 'paired_tasks': len(common),
              'gains': sorted(key for key in common if br[key]['correct'] and not ar[key]['correct']),
              'losses': sorted(key for key in common if ar[key]['correct'] and not br[key]['correct']),
              'complete': a['completed'] == b['completed'] == a['planned'],
              'cost_note': 'All attempts included; no verified gateway price. Cached input is included in total input.',
              'design_note': 'Sequential development comparison, one run per variant; gateway and model variability remain.'}
    report['by_treatment_route'] = {}
    for route in sorted({evidence_route(br[key], bc) for key in common}):
        keys = [key for key in common if evidence_route(br[key], bc) == route]
        report['by_treatment_route'][route] = {
            'tasks': len(keys), 'control_correct': sum(ar[key]['correct'] for key in keys),
            'routed_correct': sum(br[key]['correct'] for key in keys),
            'gains': sum(not ar[key]['correct'] and br[key]['correct'] for key in keys),
            'losses': sum(ar[key]['correct'] and not br[key]['correct'] for key in keys),
        }
    report['changed_cases'] = [{
        'task': key, 'initial_context_route': evidence_route(br[key], bc),
        'control_correct': ar[key]['correct'], 'routed_correct': br[key]['correct'],
        'control_sql': ar[key].get('generated_sql'), 'routed_sql': br[key].get('generated_sql'),
        'control_result': ar[key].get('result_rows'), 'routed_result': br[key].get('result_rows'),
        'control_repair': ar[key].get('hybrid_metrics'), 'routed_repair': br[key].get('hybrid_metrics'),
    } for key in sorted(common) if ar[key]['correct'] != br[key]['correct']]
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding='utf-8')
    def number(value):
        return f'{value:,.2f}' if isinstance(value, float) else str(value)
    metrics = [('Completed', 'completed'), ('Correct', 'correct'), ('Execution success', 'execution_success'),
               ('Mean final-attempt latency (s)', 'mean_seconds'),
               ('Mean all-attempt latency per unique task (s)', 'mean_all_attempt_seconds'),
               ('P50 final-attempt latency (s)', 'p50_seconds'), ('P90 final-attempt latency (s)', 'p90_seconds'),
               ('Journal span (s)', 'journal_span_seconds'), ('Requests', 'requests'), ('Request errors', 'request_errors'),
               ('Requests without usage', 'requests_without_usage'), ('Unfinished attempts', 'unfinished_attempts'),
               ('Input tokens', 'input_tokens'), ('Cached input tokens (subset)', 'cached_input_tokens'),
               ('Uncached input tokens', 'uncached_input_tokens'),
               ('Output tokens', 'output_tokens'), ('Mean first message characters', 'mean_initial_message_chars'),
               ('Initial length finishes', 'initial_length_finishes'), ('Repair tasks', 'repairs')]
    lines = [f'# {args.title}', '',
             f"Same {a['planned']} development tasks; {ac['model']}; {ac['workers']} workers; unchanged model/repair budgets.", '',
             f'| Metric | Improved control | {args.treatment_label} |', '| --- | ---: | ---: |']
    lines.extend(f'| {label} | {number(a[key])} | {number(b[key])} |' for label, key in metrics)
    lines.extend(['', '## Level Breakdown', '', f'| Level | Control correct/tasks | {args.treatment_label} correct/tasks |', '| --- | ---: | ---: |'])
    for level in ('l0', 'l1', 'l2', 'l3'):
        av, bv = a['by_level'][level], b['by_level'][level]
        lines.append(f"| {level} | {av['correct']}/{av['tasks']} | {bv['correct']}/{bv['tasks']} |")
    lines.extend(['', '## Audit Notes', '', f"Complete: {report['complete']}. Paired gains: {len(report['gains'])}; losses: {len(report['losses'])}.",
                  f"Treatment initial paths: {json.dumps(b['routes'])}.", '', report['cost_note'], '', report['design_note'],
                  '', 'Route-stratified paired results: ' + json.dumps(report['by_treatment_route']),
                  '', 'Latency percentiles use the final task attempts. All-attempt mean also includes superseded infrastructure attempts.',
                  '', 'No full-benchmark or held-out generalization claim is supported by this development comparison.',
                  '', 'Raw records and write-ahead/completion usage ledgers are retained in both run directories.'])
    args.output.with_suffix('.md').write_text('\n'.join(lines) + '\n', encoding='utf-8')
    print(json.dumps({key: value for key, value in report.items() if key != 'changed_cases'}, indent=2))


if __name__ == '__main__':
    main()
