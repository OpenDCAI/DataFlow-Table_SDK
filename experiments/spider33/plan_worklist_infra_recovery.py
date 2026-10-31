"""Offline infrastructure-only eligibility plan. No paid launch or retry mode."""

import argparse
from collections import Counter
import json
from pathlib import Path

import prepare_worklist_validation as prep
import resume_worklist_unstarted as resume
import summarize_worklist_continuation as combined

ROOT = prep.ROOT


def eligibility(job, summaries, events):
    if job['state'] == 'interrupted_unscored':
        return (not summaries, 'external_interruption_without_terminal_summary' if not summaries
                else 'terminal_summary_requires_reconciliation_not_retry')
    if job['state'] == 'completed' and job.get('error_class') == 'infra_failure':
        if len(summaries) != 1:
            return False, 'ambiguous_terminal_provenance'
        statuses = {row.get('http_status') for row in events}
        if statuses.intersection({401, 402, 403, 429}):
            return False, 'authorization_quota_or_rate_limit_needs_resolution'
        if statuses.intersection({502, 503, 504}):
            return True, 'observed_transient_model_transport_failure'
        return False, 'infrastructure_class_without_proven_transport_cause'
    if job['state'] == 'completed':
        return False, 'preserve_existing_outcome_regardless_of_correctness'
    if job['state'] == 'infra_watchdog':
        return False, 'time_guard_alone_does_not_prove_external_failure'
    if job['state'] == 'preflight_blocked':
        return False, 'offline_scoring_problem_no_paid_retry'
    return False, 'unfinished_main_queue_not_a_recovery_item'


def history_roots(output):
    roots, seen = [], set()
    while True:
        output = output.resolve()
        if output in seen or not output.is_relative_to(ROOT / 'runs'):
            raise ValueError('Unsafe continuation chain.')
        seen.add(output)
        roots.append(output / 'paid_controller')
        if output == resume.ORIGINAL:
            return roots
        receipt = prep.read(output / 'continuation.json')
        output = Path(receipt.get('previous', receipt['original']))


def plan(output):
    progress = combined.summarize(output)
    roots = history_roots(output)
    rows = []
    for job in progress['jobs']:
        summaries = [root / job['id'] / 'trial/summary.json' for root in roots
                     if (root / job['id'] / 'trial/summary.json').is_file()]
        events = [json.loads(line) for root in roots for file in (root / job['id'] / 'trial/usage-ledger').glob('*.jsonl')
                  for line in file.read_text(encoding='utf-8').splitlines() if line.strip()]
        allowed, reason = eligibility(job, summaries, events)
        rows.append({'task_id': job['task_id'], 'profile': job['profile'], 'eligible': allowed,
            'reason': reason, 'source_state': job['state'], 'source_error_class': job.get('error_class'),
            'terminal_summaries': [str(file) for file in summaries],
            'observed_http_statuses': list(dict.fromkeys(row.get('http_status') for row in events))})
    selected = [row for row in rows if row['eligible']]
    return {'model_calls': 0, 'paid_launch_available': False, 'requires_explicit_recovery_approval': True,
        'main_controller_reported_state': progress['controller_reported_state'],
        'fresh_controller_and_worker_liveness_check_required_before_launch': True,
        'eligible_count': len(selected), 'maximum_recoveries_per_task': 1,
        'original_observed_account_stop_usd': 20, 'do_not_reset_account_baseline': True,
        'original_global_request_ceiling': 1240, 'requests_already_started': progress['combined_requests_started'],
        'additional_worst_case_requests': len(selected) * 20,
        'budget_floor_must_be_checked_after_main_ends': True,
        'task_ids': [row['task_id'] for row in selected],
        'reasons': dict(Counter(row['reason'] for row in rows)), 'rows': rows,
        'scope': 'Eligibility only, not execution authorization. Preserve all attempts; never retry valid errors or select historical correct answers.'}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    report = plan(args.run)
    prep.write(args.output, report)
    print(json.dumps({key: value for key, value in report.items() if key != 'rows'}))
