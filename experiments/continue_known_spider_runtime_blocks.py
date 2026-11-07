"""Drain a stopped queue, exclude evidenced parser crashes, continue unstarted jobs.

No product mutation, retry of a valid answer, or retry of the crashing task.
Only the already recognized frozen SQLGlot projection failure is eligible.
"""

import argparse
from pathlib import Path
import subprocess
import sys
import time

import psutil
import resume_spider_formal as recovery
import run_claude_our_formal as formal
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
    circuit = progress.get('circuit_breaker') or []
    return (progress['state'] == 'circuit_stopped' and bool(known) and bool(circuit)
            and not (root / 'dispatch-stop.json').exists()
            and all(row.get('reason') == 'worker_error' and row.get('job') in failed_ids for row in circuit))


def launch(root, log_root):
    plan = formal.read(root / 'manifest.json')
    formal.common.credentials()
    quota = formal.query_quota()
    if (observed_plan_spend(plan, quota) >= plan['observed_stop_usd']
            or quota['total_available'] <= plan['reserve_usd'] * 500000):
        raise ValueError('Original model allowance or physical reserve reached.')
    with (log_root / (root.name + '.stdout.log')).open('xb') as stdout, \
            (log_root / (root.name + '.stderr.log')).open('xb') as stderr:
        return subprocess.Popen([sys.executable, '-u', str(formal.ROOT / 'experiments/resume_spider_formal.py'),
                                 '--output', str(root)], cwd=formal.ROOT, stdout=stdout, stderr=stderr,
                                creationflags=subprocess.CREATE_NO_WINDOW)


def run(roots, output, limit=3):
    output.mkdir(parents=True, exist_ok=False)
    def status(state, **values):
        formal.write(output / 'progress.json', dict(state=state, updated_utc=formal.now(), **values))
    try:
        for original in roots:
            root = original
            child = None
            for attempt in range(limit + 1):
                state = formal.read(root / 'progress.json')['state']
                if state == 'prepared':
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
                destination = root.parent / (original.name + '-' + output.name + '-continuation' + str(attempt + 1))
                recovery.prepare(destination, root, exclude_projection_errors=True)
                root, child = destination, None
            else:
                return
        status('completed', automatic_paid_retry=False)
    except Exception as error:
        status('needs_review', error_type=type(error).__name__)
        raise


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--roots', nargs='+', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    run([p.resolve() for p in args.roots], args.output.resolve())
