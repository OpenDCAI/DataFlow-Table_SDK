"""Read saved decisions to localize HTTP-budget use; never calls a model.

Consecutive reads are only hypothetical batching opportunities: a later path
may have been discovered from an earlier read. They are not proven saved calls.
"""

import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import statistics


ROOT = Path(__file__).resolve().parents[2]


def inspect_trial(path):
    summary = json.loads(path.read_text(encoding='utf-8'))
    file = path.parent / 'module-artifacts/project_decisions.jsonl'
    metadata = summary['record'].get('metadata') or {}
    baseline = metadata.get('pipeline') == 'provided_input_database_reuse_baseline'
    if not file.is_file() and not baseline:
        raise ValueError('Non-baseline trial is missing its decision evidence.')
    decisions = ([json.loads(line) for line in file.read_text(encoding='utf-8').splitlines() if line.strip()]
                 if file.is_file() else [])
    reads, groups, group, first_write = [], [], [], None
    for index, row in enumerate(decisions):
        decision = row['decision']
        action, args = decision['action'], decision.get('arguments') or {}
        if action == 'read_file':
            reads.append(args.get('path'))
            group.append(args.get('path'))
        else:
            if group:
                groups.append(group)
                group = []
        if first_write is None and action == 'write_file' and str(args.get('path', '')).endswith('.sql'):
            first_write = {'decision_number': index + 1, 'http_requests_used_before_module':
                           row.get('request_budget', {}).get('used'), 'path': args['path']}
    if group:
        groups.append(group)
    used = summary['request_budget']['used']
    calls = summary['record'].get('metadata', {}).get('extraction_module_calls') or []
    return {'task_id': summary['task_id'], 'profile': summary['profile'],
        'valid_score': summary['record'].get('error_class') != 'infra_failure'
                       and not any(row.get('error') for row in summary['score'].get('rows', [])),
        'official_correct': summary['score']['correct'], 'http_requests': used,
        'budget_exhausted': summary['request_budget']['limit'] > 0 and used >= summary['request_budget']['limit'],
        'outer_decisions': len(decisions), 'actions': dict(Counter(row['decision']['action'] for row in decisions)),
        'read_file_actions': len(reads), 'repeated_read_actions': len(reads) - len(set(reads)),
        'consecutive_read_groups': [group for group in groups if len(group) > 1],
        'hypothetical_read_batch_savings_upper_bound': sum(len(group) - 1 for group in groups),
        'first_sql_write': first_write, 'module_calls': len(calls),
        'failed_module_calls': sum(row.get('success') is False for row in calls),
        'unattributed_http_requests': used - len(decisions),
        'unattributed_scope': 'Includes native SQL, repair, rejected formats and transport attempts; '
                              'not all of this difference is productive module generation.',
        'decision_log_sha256': hashlib.sha256(file.read_bytes()).hexdigest() if file.is_file() else None,
        'no_model_baseline': baseline}


def build(queue):
    rows = [inspect_trial(path) for path in sorted(queue.glob('*/trial/summary.json'))]
    valid = [row for row in rows if row['valid_score']]
    return {'model_calls': 0, 'posthoc_only': True, 'generation_inputs_modified': False,
        'trials': len(rows), 'valid_scored_trials': len(valid),
        'valid_budget_exhausted': sum(row['budget_exhausted'] for row in valid),
        'valid_read_file_actions': sum(row['read_file_actions'] for row in valid),
        'valid_repeated_read_actions': sum(row['repeated_read_actions'] for row in valid),
        'valid_outer_decisions': sum(row['outer_decisions'] for row in valid),
        'valid_http_requests': sum(row['http_requests'] for row in valid),
        'valid_hypothetical_batch_savings_upper_bound':
            sum(row['hypothetical_read_batch_savings_upper_bound'] for row in valid),
        'mean_http_position_first_sql_write': statistics.mean(
            row['first_sql_write']['http_requests_used_before_module'] for row in valid if row['first_sql_write'])
            if any(row['first_sql_write'] for row in valid) else None,
        'warning': 'Saved decisions are intentions, not proof of tool success. Potential batching is not a '
                   'replayed gain, and missing outcomes cannot be explained causally from action counts alone.',
        'rows': rows}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--queue', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    output = args.output.resolve()
    if not output.is_relative_to(ROOT) or output.exists():
        raise SystemExit('Use a fresh report path inside the project.')
    report = build(args.queue)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, indent=2), encoding='utf-8')
    print(json.dumps({key: value for key, value in report.items() if key != 'rows'}))


if __name__ == '__main__':
    main()
