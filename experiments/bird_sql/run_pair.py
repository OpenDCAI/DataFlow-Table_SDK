"""Fixed 33-task BIRD-SQL pilot, two versions, two workers, bounded actual spend."""

import argparse
import atexit
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import time
import zipfile

from worker import load
from extraction.bird_sql.data import load_cases, database_paths, select_cases, sha256

ROOT = Path(__file__).resolve().parents[2]
OUTPUT = ROOT / 'runs/bird_sql_20261026/source_pair_r2'
ARMS = ('control52', 'current')


def read(path):
    return json.loads(path.read_text(encoding='utf-8'))


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.tmp')
    temporary.write_text(json.dumps(value, indent=2) + '\n', encoding='utf-8')
    temporary.replace(path)


def guarded_quota(queue, attempts=3):
    """Retry read-only accounting, never model requests; dispatch stays paused."""
    for attempt in range(attempts):
        try:
            return queue.quota_snapshot(os.environ['BIRD_API_BASE'], os.environ['BIRD_API_KEY'])
        except Exception as error:
            response = getattr(error, 'response', None)
            save(OUTPUT / 'quota_last_error.json', {
                'time_utc': datetime.now(timezone.utc).isoformat(),
                'error_type': type(error).__name__, 'http_status': getattr(response, 'status_code', None),
                'attempt': attempt + 1, 'model_retry': False, 'dispatch_paused': True})
            if attempt + 1 < attempts:
                time.sleep(120)
    return None


def recovery_prefix():
    launches = sorted(OUTPUT.glob('recovery*_paid_launch.json'))
    if launches:
        latest = launches[-1].name.removesuffix('paid_launch.json')
        if not (OUTPUT / (latest + 'closed.json')).exists():
            raise ValueError('The previous recovery has not closed; do not duplicate it.')
        return 'recovery' + f'{int(latest[8:-1]) + 1:02}' + '_'
    return 'recovery01_'


def recover_finished(plan):
    launches = sorted(OUTPUT.glob('recovery*_paid_launch.json'))
    if launches:
        prefix = launches[-1].name.removesuffix('paid_launch.json')
        checkpoint = read(OUTPUT / (prefix + 'closed.json'))
    else:
        checkpoint = read(OUTPUT / 'continuation_progress.json')
    if checkpoint.get('active_jobs'):
        raise ValueError('Recovery requires a quiescent checkpoint and a fresh recovery stage.')
    previous = checkpoint['finished']
    completed = {(job['arm'], int(job['question_id'])) for job in previous}
    expected = {(arm, int(identity)) for arm, identity in plan['jobs']}
    if len(completed) != len(previous) or not completed.issubset(expected):
        raise ValueError('Invalid checkpoint identities.')
    from report_pair import audit_task
    found = set()
    for arm, identity in expected:
        folder = OUTPUT / 'trials' / arm / str(identity)
        if not folder.exists():
            continue
        found.add((arm, identity))
        audit = audit_task(folder)
        if (audit['starts'] != audit['terminals']
                or any(audit[key] for key in ('unmatched_start_ids', 'unmatched_terminal_ids',
                                              'duplicate_ids', 'missing_ids', 'malformed'))):
            raise ValueError('Interrupted or unreconciled task must not be retried implicitly.')
    if found != completed:
        raise ValueError('A started task is absent from the checkpoint.')
    for job in previous:
        path = OUTPUT / 'trials' / job['arm'] / str(job['question_id']) / 'record.json'
        if (path.exists() and read(path) != job['record']) or (not path.exists() and not job['returncode']):
            raise ValueError('A prior outcome is missing or changed.')
    return previous


def command(plan, arm, question_id, output, *, offline=False):
    args = [sys.executable, str(Path(__file__).with_name('worker.py')), '--data-root', plan['data_root'],
        '--source', str(OUTPUT / 'sources' / arm), '--question-id', str(question_id), '--output', str(output)]
    return args + (['--offline'] if offline else [])


def prepare(data_root):
    if OUTPUT.exists():
        raise ValueError('Fresh experiment required.')
    rows = load_cases(data_root)
    databases = database_paths(data_root)
    selected = select_cases(rows)
    from extraction.bird_sql.score import compare
    self_matches = [{'question_id': row['question_id'], 'score': compare(databases[row['db_id']], row['SQL'], row['SQL'])}
                    for row in rows if row['question_id'] in selected]
    if any(row['score']['ex'] != 1 for row in self_matches):
        raise ValueError('Selected official reference query failed its local self-match.')
    controls = ROOT / 'runs/extraction_goal52_20261019/relational_grain_src/tableflow/extraction'
    for arm, source in [('control52', controls), ('current', ROOT / 'src/tableflow/extraction')]:
        shutil.copytree(source, OUTPUT / 'sources' / arm / 'tableflow/extraction',
                        ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
        shutil.copytree(ROOT / 'src/tableflow/core', OUTPUT / 'sources' / arm / 'tableflow/core',
                        ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
    first_per_database = {}
    for row in rows:
        first_per_database.setdefault(row['db_id'], row['question_id'])
    smoke_ids = list(first_per_database.values())[:2]
    jobs = [(arm, question_id) for index, question_id in enumerate(selected)
            for arm in (ARMS if index % 2 == 0 else ARMS[::-1])]
    jobs.sort(key=lambda job: job[1] not in smoke_ids)
    plan = {'benchmark': 'BIRD-SQL dev20240627, not BIRD-INTERACT', 'data_root': str(data_root.resolve()),
        'dev_sha256': sha256(data_root / 'dev.json'), 'database_sha256': {name: sha256(path) for name, path in databases.items()},
        'question_ids': selected, 'tasks_per_arm': len(selected), 'jobs': jobs, 'smoke_ids': smoke_ids,
        'selection': 'Lowest question ID per database/difficulty, fixed before model outcomes.',
        'workers': 2, 'max_requests_per_job': 20, 'common_max_output_tokens': 8192,
        'request_timeout_seconds': 600, 'infra_watchdog_seconds': 1800, 'observed_stop_usd': 3,
        'reserve_usd': 50, 'automatic_retry': False, 'historical_results_merged': False,
        'public_inputs': 'Question, evidence, all original SQLite tables; no reference SQL in generation.',
        'scoring': 'Exact SQLite EX and actual returned-table match; legacy normalized EX listed separately.'}
    save(OUTPUT / 'plan.json', plan)
    save(OUTPUT / 'gold_self_match.json', {'model_calls': 0, 'rows': self_matches})
    files = set((OUTPUT / 'sources').rglob('*.py'))
    files.update(Path(__file__).parent.glob('*.py'))
    files.update((ROOT / 'packages/tableflow-bench/extraction/src/extraction/bird_sql').glob('*.py'))
    files.update(ROOT / 'packages/tableflow-bench/extraction/scripts' / name for name in (
        'run_extraction_baseline.py', 'run_spider2_module_trial.py', 'run_spider2_module_paired.py'))
    hashes = {str(path.relative_to(ROOT)): sha256(path) for path in files}
    save(OUTPUT / 'runtime_lock.json', hashes)
    with zipfile.ZipFile(OUTPUT / 'runtime.zip', 'x', zipfile.ZIP_DEFLATED) as archive:
        for name in hashes:
            archive.write(ROOT / name, name)
    for arm in ARMS:
        destination = OUTPUT / 'preflight' / arm
        destination.mkdir(parents=True)
        with (destination / 'stdout.log').open('w', encoding='utf-8') as log:
            completed = subprocess.run(command(plan, arm, smoke_ids[0], destination / 'task', offline=True),
                cwd=ROOT, env={**os.environ, 'PYTHONUTF8': '1'}, stdout=log, stderr=subprocess.STDOUT, timeout=300)
        if completed.returncode or not read(destination / 'task/record.json').get('ready'):
            raise ValueError('Offline source/Entry preflight failed for ' + arm)
    save(OUTPUT / 'ready.json', {'model_calls': 0, 'both_sources_verified': True, 'plan_sha256': sha256(OUTPUT / 'plan.json')})
    print(json.dumps({'ready': True, 'tasks_per_arm': len(selected), 'smoke_ids': smoke_ids}))


def run(smoke_only, continue_unstarted=False, resume_unstarted=False):
    resume_prefix = recovery_prefix() if resume_unstarted else ''
    plan = read(OUTPUT / 'plan.json')
    lock = read(OUTPUT / 'runtime_lock.json')
    if sha256(OUTPUT / 'plan.json') != read(OUTPUT / 'ready.json')['plan_sha256']:
        raise ValueError('Prepared plan changed.')
    changed = {name: sha256(ROOT / name) for name, expected in lock.items() if sha256(ROOT / name) != expected}
    coordinator = str(Path(__file__).resolve().relative_to(ROOT))
    if changed:
        if not resume_unstarted or set(changed) != {coordinator}:
            raise ValueError('Frozen model, worker, scorer or shared runtime changed.')
        # Preserve the original lock and archive. Only scheduling/accounting code
        # changes; neither source arm, model inputs nor scoring are revised.
        previous = recover_finished(plan)
        revision = {
            'changed': {name: {'before': lock[name], 'after': value} for name, value in changed.items()},
            'reason': 'Accounting backoff, durable closure and never-started dispatch after isolated infra failure; no model retry or model/scorer change.',
            'original_lock_preserved': True, 'prior_finished': len(previous)}
        revision_path = OUTPUT / (resume_prefix + 'coordinator_revision.json')
        if revision_path.exists() and read(revision_path) != revision:
            raise ValueError('Recovery coordinator changed after its first precheck.')
        save(revision_path, revision)
        lock.update(changed)
        lock['experiments/bird_sql/report_pair.py'] = sha256(ROOT / 'experiments/bird_sql/report_pair.py')
        recovery_lock = OUTPUT / (resume_prefix + 'runtime_lock.json')
        if recovery_lock.exists() and read(recovery_lock) != lock:
            raise ValueError('Recovery runtime changed after its first precheck.')
        save(recovery_lock, lock)
        recovery_archive = OUTPUT / (resume_prefix + 'runtime.zip')
        if not recovery_archive.exists():
            with zipfile.ZipFile(recovery_archive, 'x', zipfile.ZIP_DEFLATED) as archive:
                archive.write(Path(__file__), coordinator)
                archive.write(ROOT / 'experiments/bird_sql/report_pair.py', 'experiments/bird_sql/report_pair.py')
    else:
        previous = []
    if resume_unstarted:
        if smoke_only or continue_unstarted:
            raise ValueError('Choose one continuation mode.')
        previous = recover_finished(plan)
    elif continue_unstarted:
        first = read(OUTPUT / 'closed.json')
        launch = read(OUTPUT / 'paid_launch.json')
        if (smoke_only or not launch['smoke_only'] or first['state'] != 'completed'
                or (OUTPUT / 'continuation_paid_launch.json').exists()
                or len(first['finished']) != 2 * len(plan['smoke_ids'])
                or any(job['returncode'] != 0 for job in first['finished'])):
            raise ValueError('Only a fully closed smoke stage may continue to never-started tasks.')
        previous = first['finished']
    elif (OUTPUT / 'paid_launch.json').exists():
        raise ValueError('This run was already dispatched; no automatic restart.')
    with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
        runpy.run_path(str(ROOT / 'config.local.py'))
    queue = load('bird_sql_quota', ROOT / 'packages/tableflow-bench/extraction/scripts/run_spider2_module_paired.py')
    completed = {(job['arm'], job['question_id']) for job in previous}
    pending = [(arm, int(identity)) for arm, identity in plan['jobs']
               if (not smoke_only or identity in plan['smoke_ids']) and (arm, int(identity)) not in completed]
    latest = guarded_quota(queue)
    if latest is None:
        raise ValueError('Quota unavailable after backoff; no new jobs dispatched.')
    initial = read(OUTPUT / 'paid_launch.json')['initial_quota'] if continue_unstarted or resume_unstarted else latest
    last_check = time.monotonic()
    if latest['total_available'] < 25000000:
        raise ValueError('Financial reserve before dispatch required.')
    prefix = resume_prefix if resume_unstarted else ('continuation_' if continue_unstarted else '')
    save(OUTPUT / (prefix + 'paid_launch.json'), {'started_utc': datetime.now(timezone.utc).isoformat(),
        'smoke_only': smoke_only, 'initial_quota': initial, 'maximum_jobs': len(pending),
        'observed_stop_usd': 3, 'original_closed_usd20_grant_reset': False,
        'unknown_usage_policy': 'Retain, do not retry; at most two isolated infra failures in this cohort.',
        'infra_failure_stop_count': 3, 'auth_errors_stop_immediately': True})
    active, finished, stop = [], list(previous), None
    infra_failures = sum(bool(job['returncode'] or job.get('infrastructure_failure')) for job in previous)
    def cleanup_owned_processes():
        for job in active:
            if job['process'].poll() is None:
                queue.terminate_tree(job['process'])
    atexit.register(cleanup_owned_processes)
    while pending or active:
        if time.monotonic() - last_check >= 120:
            refreshed = guarded_quota(queue)
            if refreshed is None:
                stop = 'quota_read_failed_stop_dispatch'
            else:
                latest = refreshed
            last_check = time.monotonic()
            with (OUTPUT / 'quota_checks.jsonl').open('a', encoding='utf-8') as log:
                log.write(json.dumps({'time': datetime.now(timezone.utc).isoformat(), 'quota': latest,
                                      'fresh': refreshed is not None}) + '\n')
        if initial['total_available'] - latest['total_available'] >= 1500000 or latest['total_available'] < 25000000:
            stop = 'observed_spend_stop_or_reserve'
        if latest['total_granted'] != initial['total_granted']:
            stop = 'account_grant_changed'
        if any(sha256(ROOT / name) != expected for name, expected in lock.items()):
            stop = 'runtime_changed'
        while pending and len(active) < 2 and not stop:
            arm, identity = pending.pop(0)
            destination = OUTPUT / 'trials' / arm / str(identity)
            destination.parent.mkdir(parents=True, exist_ok=True)
            stdout = (destination.parent / (str(identity) + '.log')).open('w', encoding='utf-8')
            process = subprocess.Popen(command(plan, arm, identity, destination), cwd=ROOT,
                env={**os.environ, 'PYTHONUTF8': '1', 'PYTHONUNBUFFERED': '1'}, stdout=stdout, stderr=subprocess.STDOUT)
            active.append({'arm': arm, 'question_id': identity, 'destination': destination, 'process': process,
                           'started': time.monotonic(), 'stdout': stdout})
        for job in active[:]:
            destination, process = job['destination'], job['process']
            if stop and destination.exists():
                (destination / 'stop-requested').touch()
            if time.monotonic() - job['started'] > 1800 and process.poll() is None:
                queue.terminate_tree(process)
                job['watchdog'] = True
            if process.poll() is not None:
                job['stdout'].close()
                record = read(destination / 'record.json') if (destination / 'record.json').exists() else {}
                infrastructure_failure = process.returncode != 0 or not record
                for file in (destination / 'usage-ledger').glob('*.jsonl'):
                    events = [json.loads(line) for line in file.read_text(encoding='utf-8').splitlines() if line.strip()]
                    if any(event.get('http_status') != 200 or not event.get('usage_known') for event in events):
                        infrastructure_failure = True
                    if any(event.get('http_status') in (401, 403) for event in events):
                        stop = 'authentication_or_permission_failure'
                if infrastructure_failure:
                    infra_failures += 1
                    if infra_failures >= 3:
                        stop = 'three_infrastructure_failures_stop_dispatch'
                finished.append({'arm': job['arm'], 'question_id': job['question_id'], 'returncode': process.returncode,
                                 'watchdog': job.get('watchdog', False), 'record': record,
                                 'infrastructure_failure': infrastructure_failure})
                active.remove(job)
        save(OUTPUT / (prefix + 'progress.json'), {'state': 'stopping' if stop else 'running', 'stop': stop,
            'remaining_jobs': len(pending), 'active_jobs': [{'arm': row['arm'], 'question_id': row['question_id'],
                'pid': row['process'].pid} for row in active], 'finished': finished,
            'infra_failures': infra_failures,
            'observed_account_movement_usd': (initial['total_available'] - latest['total_available']) / 500000})
        if stop and not active:
            break
        time.sleep(1)
    time.sleep(5)
    refreshed = guarded_quota(queue, attempts=1)
    if refreshed is not None:
        latest = refreshed
    save(OUTPUT / (prefix + 'closed.json'), {'state': 'stopped' if stop else 'completed', 'stop': stop, 'finished': finished,
        'remaining_jobs': len(pending), 'observed_account_movement_usd': (initial['total_available'] - latest['total_available']) / 500000,
        'latest_account_snapshot_usd': latest['total_available'] / 500000,
        'final_quota_fresh': refreshed is not None, 'automatic_retry': False, 'infra_failures': infra_failures})
    print(json.dumps({'finished': len(finished), 'stop': stop, 'observed_cost': (initial['total_available'] - latest['total_available']) / 500000}))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data-root', type=Path)
    parser.add_argument('--run-models', action='store_true')
    parser.add_argument('--smoke-only', action='store_true')
    parser.add_argument('--continue-unstarted', action='store_true')
    parser.add_argument('--resume-unstarted', action='store_true')
    args = parser.parse_args()
    run(args.smoke_only, args.continue_unstarted, args.resume_unstarted) if args.run_models else prepare(args.data_root)
