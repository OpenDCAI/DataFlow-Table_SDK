"""Audit fixed development cohorts and all recorded requests, without API calls."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from run_extraction_baseline import is_request_infrastructure_failure


def lines(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines() if line.strip()] if path.exists() else []


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run-root', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--target-correct', type=int, default=45)
    parser.add_argument('--reference-run', type=Path,
                        help='Fixed full-cohort run whose task manifest defines the target cohort.')
    args = parser.parse_args()
    reference = args.reference_run or args.run_root / 'control'
    expected = set(json.loads((reference / 'run_config.json').read_text(encoding='utf-8'))['tasks'])
    if not 1 <= args.target_correct <= len(expected):
        parser.error('--target-correct must be between 1 and the full cohort size')
    runs = []
    for config_file in sorted(args.run_root.glob('*/run_config.json')):
        directory = config_file.parent
        config = json.loads(config_file.read_text(encoding='utf-8'))
        review_only = config.get('entry_point') == 'OpenAISQLAgent.finalize_semantic_guard'
        planned = set(config['tasks'])
        records = {row['task']: row for row in lines(directory / 'records.jsonl')}
        events = [row for path in directory.glob('usage-ledger/*.jsonl') for row in lines(path)]
        starts = [row for path in directory.glob('attempt-starts/*.jsonl') for row in lines(path)]
        if records.keys() - planned or any(row['task'] not in planned for row in events + starts):
            raise ValueError(f'Unexpected task in {directory}')
        event_ids, start_ids = [row['attempt_id'] for row in events], [row['attempt_id'] for row in starts]
        if len(set(event_ids)) != len(event_ids) or len(set(start_ids)) != len(start_ids):
            raise ValueError(f'Duplicate request ID in {directory}')
        if set(event_ids) - set(start_ids):
            raise ValueError(f'Response without durable request journal in {directory}')
        complete = records.keys() == planned
        correct = sum(bool(row['correct']) for row in records.values())
        errors = sum(row.get('http_status') != 200 for row in events)
        unknown = sum(not row.get('usage_known') for row in events)
        unfinished = len(set(start_ids) - set(event_ids))
        invalid_tasks = sum(is_request_infrastructure_failure(row) for row in records.values())
        usage = [row.get('usage') or {} for row in events]
        runs.append({
            'run': directory.name, 'planned': len(planned), 'completed': len(records),
            'correct': correct, 'complete': complete,
            'evaluation_kind': 'saved_answer_review_only' if review_only else 'task_extraction',
            'full_accuracy': correct / len(planned) if complete and not review_only else None,
            'maximum_possible_correct': correct + len(planned) - len(records),
            'target_cohort': planned == expected and not review_only,
            'target_met': not review_only and planned == expected and complete and correct >= args.target_correct and not invalid_tasks,
            'latest_infrastructure_failures': invalid_tasks, 'usage_accounting_complete': not (unknown or unfinished),
            'workers': config.get('workers'), 'request_timeout_seconds': config.get('request_timeout_seconds'),
            'semantic_review': config.get('semantic_review', False), 'context_mode': config.get('context_mode'),
            'semantic_planning': config.get('semantic_planning', False),
            'column_alignment': config.get('column_alignment', False),
            'population_review': config.get('population_review', False),
            'role_bridge': config.get('role_bridge', False),
            'precision_review': config.get('precision_review', False),
            'singular_grain': config.get('singular_grain', False),
            'descriptive_binding': config.get('descriptive_binding', False),
            'fast_max_output_tokens': config.get('fast_max_output_tokens', None if review_only else 1200),
            'requests': len(events), 'request_errors': errors, 'requests_without_usage': unknown,
            'unfinished_attempts': unfinished,
            'input_tokens': sum(int(row.get('prompt_tokens') or row.get('input_tokens') or 0) for row in usage),
            'output_tokens': sum(int(row.get('completion_tokens') or row.get('output_tokens') or 0) for row in usage),
            'cached_input_tokens': sum(int((row.get('prompt_tokens_details') or {}).get('cached_tokens') or 0) for row in usage),
            'mean_seconds': sum(row['elapsed_seconds'] for row in records.values()) / len(records) if records else None,
            'sources': config['sources'],
        })
    totals = {key: sum(run[key] for run in runs) for key in (
        'requests', 'request_errors', 'requests_without_usage', 'unfinished_attempts',
        'input_tokens', 'output_tokens', 'cached_input_tokens')}
    report = {'model_calls_by_this_audit': 0, 'target_correct': args.target_correct,
              'reference_run': str(reference), 'runs': runs, 'all_trial_totals': totals,
              'estimated_cost_usd': None,
              'note': 'All trials, failures and probes are retained. Token totals are reported usage only; '
                      'missing usage is unknown cost. Cached tokens are included in input. '
                      'Incomplete trials have no full-cohort accuracy. A target pass still needs scorer and source verification.'}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding='utf-8')
    print(json.dumps({'runs': [{k: row[k] for k in ('run', 'completed', 'planned', 'correct', 'target_met', 'requests')}
                               for row in runs], 'all_trial_totals': totals}, indent=2))


if __name__ == '__main__':
    main()
