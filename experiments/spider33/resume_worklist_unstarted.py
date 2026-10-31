"""Explicitly approved continuation of never-started jobs, not a paid retry."""

import argparse
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import runpy
import subprocess
import time

import launch_worklist_validation as launch
import prepare_worklist_validation as prep

ROOT = prep.ROOT
ORIGINAL = ROOT / 'runs/spider33_20261025/worklist_validation_admitted_r3'
DEFAULT_OUTPUT = ROOT / 'runs/spider33_20261025/worklist_validation_unstarted_continuation_r1'
APPROVAL = 'call_4b4e145f1f3d4b76883f08df5feed63f'


def select_unstarted(progress, controller):
    selected = []
    for job in progress['jobs']:
        if job['state'] != 'queued':
            continue
        trial = controller / job['id'] / 'trial'
        if (job.get('started_utc') or job.get('pid') or (trial / 'summary.json').exists()
                or any(trial.glob('attempt-starts/*.jsonl')) or any(trial.glob('usage-ledger/*.jsonl'))):
            raise ValueError('Queued job has evidence of a prior paid start: ' + job['id'])
        selected.append({'task_id': job['task_id'], 'profile': job['profile']})
    if not selected:
        raise ValueError('No demonstrably unstarted jobs remain.')
    return selected


def active_original_processes(previous=ORIGINAL):
    # Return identities only; process command lines can contain private inputs.
    escaped = str(previous / 'paid_controller').replace("'", "''")
    command = "$p=Get-CimInstance Win32_Process -ErrorAction Stop | Where-Object { $_.Name -match 'python' -and $_.CommandLine -like '*" + escaped + "*' }; @($p | Select-Object -ExpandProperty ProcessId) | ConvertTo-Json -Compress"
    result = subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', command],
                            capture_output=True, text=True, check=True)
    return json.loads(result.stdout or '[]')


def continuation_command(output, authorization):
    args = list(authorization['argv_without_credentials'])
    for flag, value in (
        ('--output', str(output / 'paid_controller')),
        ('--job-selection-json', str(output / 'jobs.json')),
        ('--preflight-proof-lock-json', str(output / 'proof_lock.json')),
        ('--minimum-remaining-quota', str(max(25000000, authorization['initial_quota_floor']))),
    ):
        args[args.index(flag) + 1] = value
    return args


def prepare(output, previous=ORIGINAL):
    if output.exists() or not output.resolve().is_relative_to(ROOT / 'runs'):
        raise ValueError('Fresh owned continuation directory required.')
    if not previous.resolve().is_relative_to(ROOT / 'runs'):
        raise ValueError('Owned previous run required.')
    if active_original_processes(previous):
        raise ValueError('Original controller or trial is still live; never duplicate dispatch.')
    original_controller = previous / 'paid_controller'
    progress = prep.read(original_controller / 'progress.json')
    authorization = prep.read(ORIGINAL / 'paid_launch.json')
    selected = select_unstarted(progress, original_controller)
    queue = launch.load('continuation_queue', prep.SCRIPTS / 'run_spider2_module_paired.py')
    if queue.runtime_lock_errors(ROOT, prep.read(ORIGINAL / 'runtime_lock.json')):
        raise ValueError('Frozen evaluation changed; no paid continuation.')
    locks = prep.read(ORIGINAL / 'proof_lock.json')
    selected_locks = {row['task_id'] + '__' + row['profile']: locks[row['task_id'] + '__' + row['profile']]
                      for row in selected}
    for job, expected in selected_locks.items():
        if prep.digest(ORIGINAL / 'proofs' / job / 'preflight/preflight.json') != expected:
            raise ValueError('Offline proof changed: ' + job)
    initial = prep.read(ORIGINAL / 'paid_controller/progress.json')['initial_gateway_quota']
    authorization['initial_quota_floor'] = initial['total_available'] - 10000000
    prep.write(output / 'jobs.json', selected)
    prep.write(output / 'proof_lock.json', selected_locks)
    prep.write(output / 'continuation.json', {
        'prepared_utc': datetime.now(timezone.utc).isoformat(), 'approval_question_id': APPROVAL,
        'user_answer': 'Testing may proceed more freely.', 'original': str(ORIGINAL), 'previous': str(previous),
        'fixed_denominator': 62, 'never_started_selected': len(selected),
        'interrupted_not_retried': [job['id'] for job in progress['jobs'] if job['state'] == 'running'],
        'blocked_not_dropped': [job['id'] for job in progress['jobs'] if job['state'] == 'preflight_blocked'],
        'original_initial_quota': initial, 'absolute_dispatch_floor': authorization['initial_quota_floor'],
        'original_progress_sha256': prep.digest(original_controller / 'progress.json'),
        'script_sha256': prep.digest(Path(__file__)), 'automatic_retry': False,
        'original_ledger_totals': queue.ledger_totals(original_controller)[0],
        'argv_without_credentials': continuation_command(output, authorization),
        'original_outputs_immutable': True, 'historical_answers_merged': False})
    print(json.dumps({'prepared_unstarted': len(selected), 'model_calls': 0, 'fixed_denominator': 62}), flush=True)


def poll_spend_guard(output, *, guard=None, sleep=time.sleep, attempts=20):
    guard = guard or launch.stop_dispatch_on_observed_budget
    for attempt in range(attempts):
        try:
            return guard(output)
        except (PermissionError, FileNotFoundError, json.JSONDecodeError) as error:
            # Atomic progress replacement can briefly conflict with Windows
            # readers. A monitor read is not a failed model call or task retry.
            with (output / 'monitor_read_events.jsonl').open('a', encoding='utf-8') as handle:
                handle.write(json.dumps({'checked_utc': datetime.now(timezone.utc).isoformat(),
                    'error_type': type(error).__name__, 'attempt': attempt + 1,
                    'model_retry': False}) + '\n')
            if attempt + 1 == attempts:
                raise RuntimeError('Progress unreadable for bounded monitor window; stop rather than lose spending guard.') from error
            sleep(0.25)


def run(output, approval):
    if approval != APPROVAL:
        raise ValueError('Explicit continuation approval required.')
    receipt = prep.read(output / 'continuation.json')
    previous = Path(receipt['previous'])
    if receipt['script_sha256'] != prep.digest(Path(__file__)) or active_original_processes(previous):
        raise ValueError('Continuation script changed or original jobs still live.')
    if prep.digest(previous / 'paid_controller/progress.json') != receipt['original_progress_sha256']:
        raise ValueError('Original progress changed after selection.')
    selected = select_unstarted(prep.read(previous / 'paid_controller/progress.json'), previous / 'paid_controller')
    if selected != prep.read(output / 'jobs.json'):
        raise ValueError('Only never-started jobs may run.')
    with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
        runpy.run_path(str(ROOT / 'config.local.py'))
    queue = launch.load('continuation_runtime_queue', prep.SCRIPTS / 'run_spider2_module_paired.py')
    if queue.runtime_lock_errors(ROOT, prep.read(ORIGINAL / 'runtime_lock.json')):
        raise ValueError('Frozen runtime changed.')
    quota = queue.quota_snapshot(os.environ['BIRD_API_BASE'], os.environ['BIRD_API_KEY'])
    if quota['total_available'] <= receipt['absolute_dispatch_floor']:
        raise ValueError('Original USD20 account-movement dispatch allowance is exhausted.')
    if quota['total_granted'] != receipt['original_initial_quota']['total_granted']:
        raise ValueError('Quota top-up changes accounting; reconcile before dispatch.')
    marker = previous / 'explicit_unstarted_continuation.json'
    with marker.open('x', encoding='utf-8') as handle:
        json.dump({'output': str(output), 'approval_question_id': approval,
                   'created_utc': datetime.now(timezone.utc).isoformat()}, handle)
        handle.flush()
        os.fsync(handle.fileno())
    prep.write(output / 'launch.json', {'pid': os.getpid(), 'quota_before': quota, 'receipt': receipt})
    environment = {**os.environ, 'PYTHONUTF8': '1', 'PYTHONUNBUFFERED': '1',
        'DBT_SEND_ANONYMOUS_USAGE_STATS': 'false', 'DBT_VERSION_CHECK': 'false',
        'EXTRACTION_DEV_CAPTURE_REQUESTS': '1', 'EXTRACTION_DEV_CAPTURE_COMPLETIONS': '1'}
    with (output / 'controller.stdout.log').open('w', encoding='utf-8') as log:
        child = subprocess.Popen(receipt['argv_without_credentials'], cwd=ROOT, env=environment,
                                 stdout=log, stderr=subprocess.STDOUT)
        prep.write(output / 'processes.json', {'supervisor_pid': os.getpid(), 'controller_pid': child.pid})
        try:
            while child.poll() is None:
                poll_spend_guard(output)
                time.sleep(1)
        finally:
            if child.poll() is None:
                queue.terminate_tree(child)
    prep.write(output / 'exit.json', {'returncode': child.returncode,
        'finished_utc': datetime.now(timezone.utc).isoformat(), 'automatic_restart': False})
    launch.close_accounting(output)
    return child.returncode


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument('--run-models', action='store_true')
    parser.add_argument('--approval-question-id')
    parser.add_argument('--previous', type=Path, default=ORIGINAL)
    args = parser.parse_args()
    if args.run_models:
        raise SystemExit(run(args.output.resolve(), args.approval_question_id))
    prepare(args.output.resolve(), args.previous.resolve())
