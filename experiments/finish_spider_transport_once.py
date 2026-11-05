"""One finite transport-only recovery after an independent Spider main sweep."""

import argparse
from pathlib import Path
import time

import resume_bird_formal as process_check
import resume_spider_formal as continuation
import run_claude_our_formal as formal


TERMINAL = {'completed', 'preflight_blocked', 'resource_blocked', 'infra_watchdog'}


def retry_tasks(state, cohort, summaries):
    jobs = state.get('jobs', [])
    if (state.get('state') != 'completed' or state.get('workers_active')
            or state.get('circuit_breaker') or len(jobs) != len(cohort)
            or {job['task_id'] for job in jobs} != set(cohort)
            or any(job['state'] not in TERMINAL for job in jobs)):
        raise ValueError('A complete, unique, terminal main sweep is required.')
    pending = []
    for job in jobs:
        if (job['state'] != 'completed' or job.get('quality_valid') is not False
                or job.get('error_class') != 'infra_failure' or job.get('scorer_error')):
            continue
        record = summaries.get(job['task_id'], {}).get('record', {})
        # Only the observed transport stop is recoverable here. Other unknown
        # failures require review rather than silently broadening paid retries.
        if (record.get('task_id') == job['task_id'] and record.get('error_class') == 'infra_failure'
                and 'evaluation_transport_stopped' in str(record.get('error', ''))):
            pending.append(job['task_id'])
    return [task for task in cohort if task in pending]


def run(source, output, poll_seconds=60):
    plan = formal.read(source / 'manifest.json')
    if not plan.get('independent_replicate') or plan.get('continuation_from'):
        raise ValueError('This guard may recover an independent main sweep only, never itself.')
    if source.resolve() == output.resolve() or output.exists():
        raise ValueError('A fresh recovery directory is required.')
    status = source / 'transport-recovery-status.json'
    with (source / 'transport-recovery-admission.lock').open('x') as lock:
        lock.write(str(__import__('os').getpid()))
    owner = formal.read(source / 'coordinator_pid.json')
    while True:
        live = any(process_check.process_alive(pid)
                   for pid in [owner['pid'], *owner.get('children', {}).values()])
        parent = formal.read(source / 'progress.json')
        if live:
            formal.write(status, {'state': 'waiting_for_main_processes', 'checked_utc': formal.now(),
                                  'source': str(source), 'max_retries_per_task': 1})
            time.sleep(poll_seconds)
            continue
        if parent.get('state') != 'controllers_closed':
            formal.write(status, {'state': 'needs_review', 'checked_utc': formal.now(),
                                  'reason': 'Owner exited without terminal controller metadata.'})
            return
        break
    state = formal.read(source / 'spider/progress.json')
    summaries = {}
    for job in state.get('jobs', []):
        path = source / 'spider' / job['id'] / 'trial/summary.json'
        if path.exists():
            summaries[job['task_id']] = formal.read(path)
    try:
        tasks = retry_tasks(state, plan['benchmarks']['spider']['task_ids'], summaries)
        if not tasks:
            formal.write(status, {'state': 'closed_no_recoverable_tasks', 'checked_utc': formal.now()})
            return
        continuation.prepare(output, source, allowed_tasks=tasks)
        recovery_plan = formal.read(output / 'manifest.json')
        recovery_plan.update(automatic_paid_retry=True, transport_retry_limit_per_task=1,
                             transport_recovery_source=str(source))
        formal.write(output / 'manifest.json', recovery_plan)
        formal.write(status, {'state': 'running_finite_recovery', 'checked_utc': formal.now(),
                              'tasks': tasks, 'output': str(output), 'max_retries_per_task': 1})
        continuation.run(output)
        formal.write(status, {'state': 'closed_inspect_results', 'checked_utc': formal.now(),
                              'tasks': tasks, 'output': str(output), 'further_retries': False})
    except Exception as error:
        formal.write(status, {'state': 'needs_review', 'checked_utc': formal.now(),
                              'error_type': type(error).__name__, 'detail': str(error)})
        raise


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    run(args.source.resolve(), args.output.resolve())
