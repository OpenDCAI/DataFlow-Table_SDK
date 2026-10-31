"""Reconcile the fixed62 cohort and account movement across one interruption."""

import argparse
from collections import Counter
from datetime import datetime, timezone
import json
from pathlib import Path

import launch_worklist_validation as launch
import prepare_worklist_validation as prep
import resume_worklist_unstarted as resume


def valid_completed_outcome(job):
    return (job['state'] == 'completed' and job.get('error_class') != 'infra_failure'
            and not job.get('scorer_error'))


def summarize(output):
    receipt = prep.read(output / 'continuation.json')
    original = Path(receipt['original'])
    old = prep.read(original / 'paid_controller/progress.json')
    new = prep.read(output / 'paid_controller/progress.json')
    chain, seen, cursor = [], set(), output
    while cursor != original:
        if cursor in seen or not cursor.resolve().is_relative_to(prep.ROOT / 'runs'):
            raise ValueError('Unsafe or cyclic continuation history.')
        seen.add(cursor)
        chain.append(cursor)
        cursor = Path(prep.read(cursor / 'continuation.json').get('previous', str(original)))
    chain.reverse()
    jobs = {row['id']: {**row} for row in old['jobs']}
    for segment in chain:
        for row in jobs.values():
            if row['state'] == 'running':
                row['state'] = 'interrupted_unscored'
                row['outcome_reason'] = 'Prior process closure verified before continuation; never retried.'
        for row in prep.read(segment / 'paid_controller/progress.json')['jobs']:
            if row['id'] not in jobs or jobs[row['id']]['state'] != 'queued':
                raise ValueError('Continuation must replace only never-started queue entries.')
            jobs[row['id']] = row
    if len(jobs) != 62:
        raise ValueError('Fixed62 identities must remain present.')
    queue = launch.load('continuation_accounting_queue', prep.SCRIPTS / 'run_spider2_module_paired.py')
    usage_roots = [original, *chain[:-1]]
    previous_usage = {}
    for segment in usage_roots:
        values, _ = queue.ledger_totals(segment / 'paid_controller')
        for key, value in values.items():
            previous_usage[key] = previous_usage.get(key, 0) + value
    new_usage, _ = queue.ledger_totals(output / 'paid_controller')
    known = [row for row in jobs.values() if valid_completed_outcome(row)]
    correct = sum(row.get('score', 0) for row in known)
    initial, latest = receipt['original_initial_quota'], new.get('gateway_quota')
    quota_delta = ((initial['total_available'] - latest['total_available']) / 500000
                   if latest and initial['total_granted'] == latest['total_granted'] else None)
    return {'checked_utc': datetime.now(timezone.utc).isoformat(), 'source_checked_utc': new['checked_utc'],
        'controller_reported_state': new['state'], 'controller_liveness_not_inferred_from_state_file': True,
        'fixed_denominator': 62, 'official_scored': len(known), 'valid_outcomes': len(known),
        'submitted': sum(row.get('submitted', 0) for row in known),
        'completed_infra_failure_tasks': [row['task_id'] for row in jobs.values()
            if row['state'] == 'completed' and row.get('error_class') == 'infra_failure'],
        'confirmed_correct': correct, 'confirmed_correct_over_fixed62': correct / 62,
        'interrupted_unscored': sum(row['state'] == 'interrupted_unscored' for row in jobs.values()),
        'offline_unscored': sum(row['state'] == 'preflight_blocked' for row in jobs.values()),
        'other_unscored_state_counts': dict(Counter(row['state'] for row in jobs.values()
            if row['state'] not in {'completed', 'preflight_blocked', 'interrupted_unscored', 'queued', 'running'})),
        'completed_but_scorer_unscored': sum(row['state'] == 'completed' and bool(row.get('scorer_error')) for row in jobs.values()),
        'queued': sum(row['state'] == 'queued' for row in jobs.values()),
        'running_reported': sum(row['state'] == 'running' for row in jobs.values()),
        'old_usage_preserved': previous_usage, 'new_usage': new_usage,
        'combined_requests_started': previous_usage.get('requests_started', 0) + new_usage.get('requests_started', 0),
        'combined_requests_completed': previous_usage.get('requests_completed', 0) + new_usage.get('requests_completed', 0),
        'observed_original_account_delta_usd': quota_delta,
        'latest_account_balance_usd': latest['total_available'] / 500000 if latest else None,
        'cost_scope': 'Observed account movement since original launch, including interruption; not a per-request invoice.',
        'historical_answers_merged': False, 'target_verified': False, 'jobs': list(jobs.values())}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=resume.DEFAULT_OUTPUT)
    args = parser.parse_args()
    report = summarize(args.output)
    prep.write(args.output / 'combined_progress.json', report)
    print(json.dumps({key: value for key, value in report.items() if key != 'jobs'}))
