"""Drain a stopped queue, exclude evidenced parser crashes, continue unstarted jobs.

No product mutation, retry of a valid answer, or retry of the crashing task.
Only evidenced frozen SQLGlot crashes or absent official scoring inputs qualify.
"""

import argparse
from pathlib import Path
import subprocess
import sys
import time

import psutil
import resume_spider_formal as recovery
import run_claude_our_formal as formal
import audit_claude_our_formal as auditor
from eval_model_windows import observed_plan_spend
from run_prepared_spider_sequence import closed_sweep


def owner_alive(root):
    owner_file = root / 'coordinator_pid.json'
    if not owner_file.exists():
        return False
    owner = formal.read(owner_file)
    for pid in [owner['pid'], *owner.get('children', {}).values()]:
        try:
            command = psutil.Process(pid).cmdline()
            if any(Path(arg).is_absolute() and Path(arg).resolve() == root for arg in command):
                return True
        except (psutil.NoSuchProcess, OSError, ValueError):
            pass
    return False


def eligible(root):
    progress = formal.read(root / 'spider/progress.json')
    known = recovery.projection_runtime_failures(root)
    failed_ids = {job['id'] for job in progress['jobs'] if job['task_id'] in known}
    missing_ids = {job['id'] for job in progress['jobs']
                   if job['state'] == 'preflight_error' and auditor.missing_reference_preflight(root, job)}
    circuit = progress.get('circuit_breaker') or []
    return (progress['state'] == 'circuit_stopped' and bool(failed_ids | missing_ids) and bool(circuit)
            and not (root / 'dispatch-stop.json').exists()
            and all((row.get('reason') == 'worker_error' and row.get('job') in failed_ids)
                    or (row.get('reason') == 'preflight_error'
                        and row.get('detail') == 'preflight_process_failed' and row.get('job') in missing_ids)
                    for row in circuit))


def launch(root, log_root):
    plan = formal.read(root / 'manifest.json')
    formal.common.credentials()
    try:
        quota = formal.cached_quota(root)
    except (OSError, KeyError, RuntimeError):
        quota = formal.query_quota()
    if (observed_plan_spend(plan, quota) >= plan['observed_stop_usd']
            or quota['total_available'] <= plan['reserve_usd'] * 500000):
        raise ValueError('Original model allowance or physical reserve reached.')
    with (log_root / (root.name + '.stdout.log')).open('xb') as stdout, \
            (log_root / (root.name + '.stderr.log')).open('xb') as stderr:
        return subprocess.Popen([sys.executable, '-u', str(formal.ROOT / 'experiments/resume_spider_formal.py'),
                                 '--output', str(root)], cwd=formal.ROOT, stdout=stdout, stderr=stderr,
                                creationflags=subprocess.CREATE_NO_WINDOW)


def close_exhausted(root):
    """Close a zero-job continuation only with exact fixed-cohort coverage."""
    plan = formal.read(root / 'manifest.json')
    if plan.get('spider_pending') != 0:
        return False
    jobs = formal.read(root / 'spider_jobs.json')
    retained = formal.read(root / 'retained_spider_valid.json')
    excluded = formal.read(root / 'offline_exclusions.json')
    valid = {job['task_id'] for job in retained}
    cohort = set(plan['benchmarks']['spider']['task_ids'])
    if jobs or len(valid) != len(retained) or valid & set(excluded) or valid | set(excluded) != cohort:
        raise ValueError('Zero pending jobs do not prove fixed-cohort completion.')
    if owner_alive(root) or any(file.stat().st_size for file in root.rglob('*.jsonl')):
        raise ValueError('A zero-call closure cannot contain active or paid attempts.')
    recovery.verify_lock(root)
    formal.write(root / 'spider/progress.json', dict(state='completed', workers_active=0, jobs=[],
        circuit_breaker=[], noop_closure=True, fixed_cohort_coverage=dict(valid=len(valid), unscored=len(excluded)),
        model_calls=0, updated_utc=formal.now()))
    formal.write(root / 'progress.json', dict(state='controllers_closed',
        children={'spider': {'exit_code': 0, 'pid': None}}, noop_closure=True, updated_utc=formal.now()))
    auditor.audit(root)
    return True


def quota_read_with_backoff(operation, notify):
    """Retry only read-only HTTP429, respecting delay; never retry a model call."""
    for attempt in range(3):
        try:
            return operation()
        except Exception as error:
            response = getattr(error, 'response', None)
            if getattr(response, 'status_code', None) != 429 or attempt == 2:
                raise
            try:
                delay = max(15, int(response.headers.get('retry-after', '60')))
            except ValueError:
                delay = 60
            if delay > 300:
                raise
            notify(delay)
            time.sleep(delay)
    raise AssertionError('Bounded read-only quota check ended unexpectedly.')


def run(roots, output, limit=6):
    output.mkdir(parents=True, exist_ok=False)
    def status(state, **values):
        formal.write(output / 'progress.json', dict(state=state, updated_utc=formal.now(), **values))
    original_quota = formal.query_quota
    formal.query_quota = lambda: quota_read_with_backoff(original_quota,
        lambda delay: status('waiting_readonly_quota', root=str(root),
                             retry_after_seconds=delay, model_requests_added=0))
    try:
        for original in roots:
            root = original
            child = None
            for attempt in range(limit + 1):
                state = formal.read(root / 'progress.json')['state']
                if state == 'prepared':
                    if close_exhausted(root):
                        status('closed_round', root=str(root), noop_closure=True)
                        break
                    child = launch(root, output)
                while (child is not None and child.poll() is None) or owner_alive(root):
                    status('running', root=str(root), operational_recoveries=attempt)
                    time.sleep(15)
                if closed_sweep(root):
                    status('closed_round', root=str(root))
                    break
                if attempt >= limit or not eligible(root):
                    status('needs_review', root=str(root), automatic_paid_retry=False)
                    return
                repeat = formal.read(root / 'manifest.json')['replicate']
                destination = root.parent / f'replicate-{repeat:02}-spider-{output.name}-continuation{attempt + 1:02}'
                recovery.prepare(destination, root, exclude_projection_errors=True)
                root, child = destination, None
            else:
                return
        status('completed', automatic_paid_retry=False)
    except Exception as error:
        status('needs_review', error_type=type(error).__name__)
        raise
    finally:
        formal.query_quota = original_quota


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--roots', nargs='+', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--max-continuations', type=int, choices=range(7), default=6)
    args = parser.parse_args()
    run([p.resolve() for p in args.roots], args.output.resolve(), args.max_continuations)
