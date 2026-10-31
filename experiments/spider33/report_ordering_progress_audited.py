"""Read-only task-quality audit across disjoint ordering validation segments."""

import json
from pathlib import Path

import launch_worklist_validation as launch
import prepare_worklist_validation as prep
import resume_ordering_unstarted as recovery

ROOT = prep.ROOT


def audit_job(job, segment):
    row = dict(job, segment=str(segment), original_state=job['state'])
    if job['state'] != 'completed':
        row['valid_outcome'] = False
        row['audit_reason'] = 'not_completed'
        return row
    path = segment / 'paid_controller' / job['id'] / 'trial/summary.json'
    if not path.is_file():
        row.update(valid_outcome=False, audit_reason='missing_summary')
        return row
    summary = prep.read(path)
    record = summary.get('record') or {}
    budget = summary.get('request_budget')
    if not isinstance(budget, dict):
        row.update(valid_outcome=False, audit_reason='missing_request_budget')
        return row
    used, limit = budget.get('used'), budget.get('limit')
    zero_baseline = (record.get('metadata') or {}).get('pipeline') == 'provided_input_database_reuse_baseline'
    cap_verified = (type(used) is int and 0 <= used <= 20 and
                    (limit == 20 or used == limit == 0 and zero_baseline))
    row.update(model_requests=used, request_budget=budget, model_request_cap_verified=cap_verified)
    if not cap_verified:
        row.update(valid_outcome=False, audit_reason='unverified_or_exceeded_model_request_cap')
        return row
    error = str(record.get('error') or '')
    # Attribute an explicit OS resource failure to infrastructure even when an
    # older adapter flattened it to agent_failure. Do not repair its answer.
    signatures = ('[WinError 1450]', 'MemoryError', "No module named 'unittest.case'")
    if any(marker in error for marker in signatures):
        row.update(valid_outcome=False, audit_reason='explicit_local_resource_or_dependency_failure',
                   raw_error=error, audit_error_class='infra_failure')
        return row
    score = summary.get('score') or {}
    if record.get('error_class') == 'infra_failure' or any(r.get('error') for r in score.get('rows', [])):
        row.update(valid_outcome=False, audit_reason='infra_or_scorer_error')
        return row
    if row.get('score') != score.get('correct') or row.get('submitted') != score.get('submitted'):
        raise ValueError('Progress and final official score disagree: ' + row['id'])
    row.update(valid_outcome=True, audit_reason='official_completed_outcome',
               summary_sha256=prep.digest(path))
    return row


def replace_unstarted(previous, selected, new_jobs, segment):
    selected_ids = {r['task_id'] + '__' + r['profile'] for r in selected}
    for identity in selected_ids:
        row = previous[identity]
        if row['state'] != 'queued' or row.get('pid') or row.get('started_utc'):
            raise ValueError('Continuation overlaps a previously started job.')
    if new_jobs and {j['id'] for j in new_jobs} != selected_ids:
        raise ValueError('Continuation task manifest changed.')
    result = dict(previous)
    if new_jobs:
        result.update({job['id']: dict(job, segment=str(segment)) for job in new_jobs})
    return result


def collect(original=recovery.ORIGINAL, continuation=recovery.OUTPUT):
    continuations = [continuation]
    additional = ROOT / 'runs/spider33_20261026/ordering_fixed62_r3_unstarted_r2'
    if continuation == recovery.OUTPUT and (additional / 'continuation.json').is_file():
        continuations.append(additional)
    segments = [original, *continuations]
    latest = segments[-1]
    old = prep.read(original / 'paid_controller/progress.json')
    partition = {job['id']: dict(job, segment=str(original)) for job in old['jobs']}
    for segment in continuations:
        path = segment / 'paid_controller/progress.json'
        progress = prep.read(path) if path.is_file() else {'jobs': []}
        partition = replace_unstarted(partition, prep.read(segment / 'jobs.json'), progress['jobs'], segment)
    rows = []
    for job in partition.values():
        segment = Path(job['segment'])
        row = audit_job(job, segment)
        row['segment_terminal'] = segment != latest or (segment / 'exit.json').is_file()
        rows.append(row)
    if len(rows) != 62 or len({r['id'] for r in rows}) != 62:
        raise ValueError('Fixed62 partition failed.')
    valid = [r for r in rows if r['valid_outcome']]
    mechanisms = {}
    for row in valid:
        mechanism = row.get('delivery_mechanism') or 'unknown'
        bucket = mechanisms.setdefault(mechanism, {'valid_tasks': 0, 'correct': 0,
                                                   'submitted': 0, 'model_requests': 0})
        bucket['valid_tasks'] += 1
        bucket['correct'] += row.get('score', 0)
        bucket['submitted'] += row.get('submitted', 0)
        bucket['model_requests'] += row.get('model_requests', 0)
    baseline = prep.read(ROOT / 'runs/spider33_20261026/worklist_closed_audited_r1.json')
    old_valid = {r['task_id']: r for r in baseline['jobs'] if r['state'] == 'completed'
                 and r.get('error_class') != 'infra_failure' and not r.get('scorer_error')}
    paired = [r for r in valid if r['task_id'] in old_valid]
    queue = launch.load('ordering_audited_usage', prep.SCRIPTS / 'run_spider2_module_paired.py')
    usage = {}
    for segment in segments:
        part, _ = queue.ledger_totals(segment / 'paid_controller')
        for key, value in part.items():
            if isinstance(value, (int, float)):
                usage[key] = usage.get(key, 0) + value
    account = {}
    initial = old['initial_gateway_quota']
    for segment in reversed(segments):
        closed_path = segment / 'paid_controller/pilot_accounting.json'
        quota_path = segment / 'paid_controller/quota_snapshot.json'
        if closed_path.is_file():
            snapshot = prep.read(closed_path)
            final = snapshot.get('final')
        elif quota_path.is_file():
            snapshot = prep.read(quota_path)
            final = snapshot.get('quota')
        else:
            continue
        if final and final['total_granted'] == initial['total_granted']:
            account = {'checked_utc': snapshot['checked_utc'],
                       'observed_account_movement_usd': (initial['total_available'] - final['total_available']) / 500000,
                       'remaining_balance_usd': final['total_available'] / 500000,
                       'scope': 'All scheduling segments, account observation rather than itemized invoice.'}
            break
    correct = sum(r.get('score', 0) for r in valid)
    report = {'checked_utc': recovery.now(), 'fixed_denominator': 62,
              'valid_outcomes': len(valid), 'official_correct': correct,
              'confirmed_correct_over_fixed62': correct / 62,
              'submitted_valid': sum(r.get('submitted', 0) for r in valid),
              'not_started': sum(r['state'] == 'queued' for r in rows),
              'running': sum(r['state'] == 'running' and not r['segment_terminal'] for r in rows),
              'interrupted_or_invalid_finished': sum(not r['valid_outcome'] and
                  (r['state'] not in {'running', 'queued'} or r['state'] == 'running' and r['segment_terminal']) for r in rows),
              'common_valid': len(paired),
              'baseline_common_correct': sum(old_valid[r['task_id']].get('score', 0) for r in paired),
              'current_common_correct': sum(r.get('score', 0) for r in paired),
              'usage': usage, 'account': account, 'jobs': rows,
              'mechanism_breakdown': mechanisms,
              'all_valid_outcomes_with_verified_request_cap': all(r['model_request_cap_verified'] for r in valid),
              'target_verified': len(valid) == 62 and correct / 62 >= .33,
              'historical_answers_merged': False, 'raw_records_modified': False}
    prep.write(latest / 'audited_progress.json', report)
    return report


if __name__ == '__main__':
    print(json.dumps({k: v for k, v in collect().items() if k != 'jobs'}, ensure_ascii=False, indent=2))
