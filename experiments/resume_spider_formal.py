"""Resume only unscored Spider jobs without changing the frozen experiment."""

import argparse
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

import audit_claude_our_formal as auditor
import run_claude_our_formal as formal
from eval_quota import spent_usd


def selection(cohort, canonical, blocked, scorer_errors):
    valid = {job['task_id'] for job in canonical}
    excluded = set(blocked) | set(scorer_errors)
    if len(valid) != len(canonical):
        raise ValueError('Duplicate valid outcomes are not a continuation.')
    if not valid.issubset(cohort) or not excluded.issubset(cohort):
        raise ValueError('Outcome outside the fixed cohort.')
    return [task for task in cohort if task not in valid and task not in excluded]


def verify_lock(root):
    for name, expected in formal.read(root / 'runtime_lock.json').items():
        if formal.digest(formal.ROOT / name) != expected:
            raise ValueError('Frozen runtime changed: ' + name)


def prepare(root, previous, *, allowed_tasks=None):
    if root.exists():
        raise ValueError('Use a fresh continuation directory.')
    if formal.read(previous / 'progress.json')['state'] != 'controllers_closed':
        raise ValueError('Previous controllers must be closed before preparing a continuation.')
    import resume_bird_formal
    owner = formal.read(previous / 'coordinator_pid.json')
    if any(resume_bird_formal.process_alive(pid)
           for pid in [owner['pid'], *owner.get('children', {}).values()]):
        raise ValueError('Previous evaluation owner is still alive.')
    verify_lock(previous)
    with redirect_stdout(io.StringIO()):
        auditor.audit(previous)
    canonical = formal.read(previous / 'canonical_readout.json')
    if canonical['accounting']['duplicates']:
        raise ValueError('Audit duplicates must be resolved before paid work.')
    old = formal.read(previous / 'manifest.json')
    if old['model'] != 'claude-sonnet-5':
        confirmation = formal.read(previous / 'route-confirmation.json')
        if confirmation.get('model') != old['model']:
            raise ValueError('Continuation requires the same explicitly confirmed model route.')
    progress = formal.read(previous / 'spider/progress.json')
    scorer_errors = {job['task_id']: 'Existing scorer error; no paid retry'
                     for job in progress['jobs'] if job.get('scorer_error')}
    blocked = canonical['spider']['resource_blocks']
    retained = canonical['spider']['jobs']
    cohort = old['benchmarks']['spider']['task_ids']
    pending = selection(cohort, retained, blocked, scorer_errors)
    if allowed_tasks is not None:
        allowed_tasks = set(allowed_tasks)
        if not allowed_tasks.issubset(pending):
            raise ValueError('Recovery allowlist contains a retained or excluded task.')
        pending = [task for task in pending if task in allowed_tasks]
    formal.common.credentials()
    quota = formal.query_quota()
    spent = spent_usd(old['opening_quota'], quota)
    if quota['total_available'] <= old['reserve_usd'] * 500000 or spent >= old['observed_stop_usd']:
        raise ValueError('Original shared budget/reserve prevents more admissions.')
    root.mkdir(parents=True)
    shutil.copytree(previous / 'stable_profile_r1/source', root / 'stable_profile_r1/source')
    shutil.copy2(previous / 'runtime_lock.json', root / 'runtime_lock.json')
    if (previous / 'route-confirmation.json').exists():
        shutil.copy2(previous / 'route-confirmation.json', root / 'route-confirmation.json')
    formal.write(root / 'retained_spider_valid.json', retained)
    exclusions = {**{task: 'Existing reference-data preflight block' for task in blocked}, **scorer_errors}
    formal.write(root / 'offline_exclusions.json', exclusions)
    formal.write(root / 'spider_jobs.json', [{'task_id': task, 'profile': 'enhanced'} for task in pending])
    plan = {**old, 'created_utc': formal.now(), 'continuation_from': str(previous),
            'independent_replicate': False, 'same_replicate_continuation': True,
            'actual_preparation_quota': quota, 'active_benchmarks': ['spider'],
            'workers': {'spider': 4, 'bird': 0}, 'spider_pending': len(pending),
            'spider_prior_valid_retained': len(retained),
            'coordinator': str(Path(__file__).resolve()), 'coordinator_sha256': formal.digest(Path(__file__)),
            'source_snapshot': str(root / 'stable_profile_r1/source'),
            'offline_exclusions': exclusions, 'automatic_paid_retry': False}
    if allowed_tasks is not None:
        plan['recovery_allowlist'] = pending
    formal.write(root / 'manifest.json', plan)
    formal.write(root / 'continuation_provenance.json', {
        'origin': str(previous), 'prior_progress_sha256': formal.digest(previous / 'spider/progress.json'),
        'canonical_readout_sha256': formal.digest(previous / 'canonical_readout.json'),
        'all_valid_correct_and_wrong_retained': True, 'retained_tasks': [j['task_id'] for j in retained],
        'scheduled_tasks': pending, 'offline_exclusions': exclusions,
        'source_hashes_equal': True, 'new_calls_for_retained_tasks': 0})
    formal.write(root / 'shared_quota.json', {'verified': True, 'checked_utc': formal.now(), 'quota': quota})
    formal.write(root / 'progress.json', {'state': 'prepared', 'updated_utc': formal.now()})
    print(json.dumps({'pending': pending, 'retained': len(retained), 'excluded': exclusions,
                      'available_usd': quota['total_available'] / 500000, 'shared_debit_usd': spent}))


def worker_environment(plan, kind):
    env = {**os.environ, 'PYTHONUTF8': '1', 'PYTHONUNBUFFERED': '1'}
    if kind == 'spider':
        limit = plan.get('trial_memory_limit_mib', 0)
        if type(limit) is not int or limit < 0:
            raise ValueError('Invalid frozen trial memory limit.')
        env['TABLEFLOW_TRIAL_MEMORY_LIMIT_MIB'] = str(limit)
    return env


def bind_worker_model(root):
    plan = formal.read(root / 'manifest.json')
    model = plan['model']
    if model not in ('claude-sonnet-5', 'gpt-5.6-terra', 'deepseek-v4-flash'):
        raise ValueError('Unsupported continuation model; no default fallback.')
    if model != 'claude-sonnet-5' and formal.read(root / 'route-confirmation.json').get('model') != model:
        raise ValueError('Continuation model route was not explicitly confirmed.')
    formal.common.MODEL = model


def run(root):
    plan = formal.read(root / 'manifest.json')
    kinds = plan.get('active_benchmarks', ['spider'])
    if len(kinds) != 1 or kinds[0] not in ('spider', 'bird'):
        raise ValueError('Exactly one benchmark must be admitted by this continuation.')
    kind = kinds[0]
    if plan['coordinator_sha256'] != formal.digest(Path(__file__)):
        raise ValueError('Coordinator hash changed.')
    if formal.read(root / 'progress.json')['state'] != 'prepared':
        raise ValueError('Do not restart a previously launched continuation.')
    verify_lock(root)
    formal.common.credentials()
    cached = formal.read(root / 'shared_quota.json')
    from datetime import datetime, timezone
    if (datetime.now(timezone.utc) - datetime.fromisoformat(cached['checked_utc'])).total_seconds() >= 120:
        formal.write(root / 'shared_quota.json', {'verified': True, 'checked_utc': formal.now(),
                                                 'quota': formal.query_quota()})
    with (root / (kind + '.controller.log')).open('wb') as log:
        child = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), '--output', str(root), '--worker', '--kind', kind],
            cwd=formal.ROOT, stdout=log, stderr=subprocess.STDOUT,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0,
            env=worker_environment(plan, kind))
    formal.write(root / 'coordinator_pid.json', {'pid': os.getpid(), 'children': {kind: child.pid}})
    checked, failures, interval = time.monotonic(), 0, 120
    while child.poll() is None:
        if time.monotonic() - checked >= interval:
            try:
                quota = formal.query_quota()
                formal.write(root / 'shared_quota.json', {'verified': True, 'checked_utc': formal.now(), 'quota': quota})
                failures, interval = 0, 120
                spent = spent_usd(plan['opening_quota'], quota)
                if spent >= plan['observed_stop_usd'] or quota['total_available'] <= plan['reserve_usd'] * 500000:
                    formal.write(root / 'dispatch-stop.json', {'reason': 'original_shared_budget_or_reserve'})
            except Exception as error:
                failures += 1
                response = getattr(error, 'response', None)
                status = getattr(response, 'status_code', None)
                try:
                    interval = max(120, int(response.headers.get('retry-after', '120'))) if response is not None else 120
                except ValueError:
                    interval = 120
                last = formal.read(root / 'shared_quota.json')
                formal.write(root / 'shared_quota.json', {**last, 'verified': False, 'http_status': status})
                if failures >= 3 or status in (401, 402, 403):
                    formal.write(root / 'dispatch-stop.json', {'reason': 'quota_unverified'})
            checked = time.monotonic()
        if kind == 'bird' and (root / 'dispatch-stop.json').exists() and not (root / 'bird/dispatch-stop.json').exists():
            formal.write(root / 'bird/dispatch-stop.json', formal.read(root / 'dispatch-stop.json'))
        formal.write(root / 'progress.json', {'state': 'running', 'updated_utc': formal.now(),
            'children': {kind: {'pid': child.pid, 'running': child.poll() is None, 'exit_code': child.poll()}},
            'stop_requested': (root / 'dispatch-stop.json').exists()})
        time.sleep(5)
    formal.write(root / 'progress.json', {'state': 'controllers_closed', 'updated_utc': formal.now(),
        'children': {kind: {'pid': child.pid, 'exit_code': child.returncode}},
        'note': 'Inspect canonical outcomes; closure does not imply every task scored.'})
    auditor.audit(root)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--previous', type=Path)
    parser.add_argument('--prepare-only', action='store_true')
    parser.add_argument('--worker', action='store_true')
    parser.add_argument('--kind', choices=('spider', 'bird'), default='spider')
    args = parser.parse_args()
    root = args.output.resolve()
    if args.prepare_only:
        prepare(root, args.previous.resolve())
    elif args.worker:
        bind_worker_model(root)
        formal.worker(root, args.kind)
    else:
        run(root)
