"""Scheduling-only recovery of never-started ordering validation jobs."""

import argparse
from contextlib import redirect_stderr, redirect_stdout
import ctypes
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
from resume_worklist_unstarted import active_original_processes, select_unstarted

ROOT = prep.ROOT
ORIGINAL = ROOT / 'runs/spider33_20261026/ordering_fixed62_r3'
OUTPUT = ROOT / 'runs/spider33_20261026/ordering_fixed62_r3_unstarted_r1'


def now():
    return datetime.now(timezone.utc).isoformat()


def memory_status():
    class Status(ctypes.Structure):
        _fields_ = [('length', ctypes.c_ulong), ('load', ctypes.c_ulong)] + [
            (name, ctypes.c_ulonglong) for name in (
                'total_physical', 'free_physical', 'total_commit', 'free_commit',
                'total_virtual', 'free_virtual', 'free_extended')]
    value = Status()
    value.length = ctypes.sizeof(value)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(value)):
        raise OSError('Cannot verify local memory availability.')
    return {name: getattr(value, name) for name in ('free_physical', 'free_commit', 'load')}


def continuation_command(original_command, output, initial_quota):
    argv = list(original_command)
    floor = max(25000000, initial_quota['total_available'] - 10000000)
    for flag, value in (
        ('--output', str(output / 'paid_controller')),
        ('--job-selection-json', str(output / 'jobs.json')),
        ('--workers', '2'), ('--minimum-remaining-quota', str(floor)),
    ):
        argv[argv.index(flag) + 1] = value
    return argv


def check_original(original=ORIGINAL):
    if active_original_processes(original):
        raise ValueError('Original evaluation is still live; refuse duplicate dispatch.')
    authorization = prep.read(original / 'paid_launch.json')
    for file, key in (('runtime_lock.json', 'runtime_lock_sha256'),
                      ('jobs.json', 'jobs_sha256'),
                      ('public_input_lock.json', 'public_input_lock_sha256')):
        if prep.digest(original / file) != authorization[key]:
            raise ValueError('Original manifest changed: ' + file)
    queue = launch.load('ordering_continuation_lock', prep.SCRIPTS / 'run_spider2_module_paired.py')
    if queue.runtime_lock_errors(ROOT, prep.read(original / 'runtime_lock.json')):
        raise ValueError('Frozen evaluated runtime changed; no dispatch.')
    return authorization, queue


def prepare(output=OUTPUT):
    if output.exists() or not output.resolve().is_relative_to(ROOT / 'runs'):
        raise ValueError('Fresh owned continuation directory required.')
    authorization, queue = check_original()
    progress_path = ORIGINAL / 'paid_controller/progress.json'
    progress = prep.read(progress_path)
    selected = select_unstarted(progress, ORIGINAL / 'paid_controller')
    initial = progress['initial_gateway_quota']
    memory = memory_status()
    if memory['free_physical'] < 4 * 1024 ** 3 or memory['free_commit'] < 8 * 1024 ** 3:
        raise ValueError('Insufficient memory headroom; no paid dispatch.')
    prep.write(output / 'jobs.json', selected)
    prep.write(output / 'continuation.json', {
        'created_utc': now(), 'original': str(ORIGINAL), 'fixed_denominator': 62,
        'authorization_source': 'active_user_goal_and_standing_autonomous_testing_instruction',
        'scheduling_only_change': '4 to 2 isolated workers after local worker failures',
        'cause_observed': ['MemoryError while encoding a 130KB-or-smaller request snapshot',
                           'transient unittest.case import failure', 'controller disappeared'],
        'root_cause_confirmed': False, 'memory_at_preparation': memory,
        'never_started_selected': len(selected), 'automatic_retries': False,
        'previously_started_not_retried': [j['id'] for j in progress['jobs'] if j['state'] != 'queued'],
        'original_initial_quota': initial, 'absolute_dispatch_floor': max(25000000, initial['total_available'] - 10000000),
        'original_progress_sha256': prep.digest(progress_path),
        'jobs_sha256': prep.digest(output / 'jobs.json'), 'script_sha256': prep.digest(Path(__file__)),
        'original_ledger_totals': queue.ledger_totals(ORIGINAL / 'paid_controller')[0],
        'argv_without_credentials': continuation_command(authorization['argv_without_credentials'], output, initial),
        'original_outputs_immutable': True, 'historical_answers_merged': False,
        'observed_stop_usd_shared_across_segments': 20})
    print(json.dumps({'selected_never_started': len(selected), 'model_calls': 0, 'workers': 2}), flush=True)


def summarize(output=OUTPUT):
    original = prep.read(ORIGINAL / 'paid_controller/progress.json')
    continuation_path = output / 'paid_controller/progress.json'
    continuation = prep.read(continuation_path) if continuation_path.exists() else {'jobs': []}
    replaced = {j['id'] for j in continuation['jobs']}
    jobs = [dict(j, segment=str(ORIGINAL)) for j in original['jobs'] if j['id'] not in replaced]
    jobs.extend(dict(j, segment=str(output)) for j in continuation['jobs'])
    # This is a disjoint partition, not best-of merging of repeated attempts.
    if len(jobs) != 62 or len({j['id'] for j in jobs}) != 62:
        raise ValueError('Fixed cohort has missing or duplicate jobs.')
    valid = [j for j in jobs if j['state'] == 'completed'
             and j.get('error_class') != 'infra_failure' and not j.get('scorer_error')]
    correct = sum(j.get('score', 0) for j in valid)
    baseline = prep.read(ROOT / 'runs/spider33_20261026/worklist_closed_audited_r1.json')
    old = {j['task_id']: j for j in baseline['jobs'] if j['state'] == 'completed'
           and j.get('error_class') != 'infra_failure' and not j.get('scorer_error')}
    paired = [j for j in valid if j['task_id'] in old]
    report = {'checked_utc': now(), 'fixed_denominator': 62, 'valid_outcomes': len(valid),
              'official_correct': correct, 'confirmed_correct_over_fixed62': correct / 62,
              'submitted': sum(j.get('submitted', 0) for j in valid),
              'remaining_never_started': sum(j['state'] == 'queued' for j in jobs),
              'continuation_workers_active': continuation.get('workers_active', 0),
              'prior_segment_interrupted_not_retried': [j['id'] for j in jobs
                  if j['segment'] == str(ORIGINAL) and j['state'] not in {'queued', 'completed'}],
              'common_valid': len(paired), 'baseline_common_correct': sum(old[j['task_id']].get('score', 0) for j in paired),
              'current_common_correct': sum(j.get('score', 0) for j in paired),
              'target_verified': len(valid) == 62 and correct / 62 >= .33,
              'jobs': jobs, 'historical_answers_merged': False,
              'scope': 'Disjoint scheduling segments of one frozen run, with 3 interrupted cases retained unscored.'}
    prep.write(output / 'combined_progress.json', report)
    return report


def run(output=OUTPUT):
    receipt = prep.read(output / 'continuation.json')
    authorization, queue = check_original()
    if receipt['script_sha256'] != prep.digest(Path(__file__)):
        raise ValueError('Recovery script changed after preparation.')
    if receipt['original_progress_sha256'] != prep.digest(ORIGINAL / 'paid_controller/progress.json'):
        raise ValueError('Prior progress changed after selection.')
    selected = select_unstarted(prep.read(ORIGINAL / 'paid_controller/progress.json'), ORIGINAL / 'paid_controller')
    if selected != prep.read(output / 'jobs.json') or receipt['jobs_sha256'] != prep.digest(output / 'jobs.json'):
        raise ValueError('Only never-started jobs may be dispatched.')
    expected = continuation_command(authorization['argv_without_credentials'], output, receipt['original_initial_quota'])
    if expected != receipt['argv_without_credentials']:
        raise ValueError('Continuation command changed.')
    with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
        runpy.run_path(str(ROOT / 'config.local.py'))
    quota = queue.quota_snapshot(os.environ['BIRD_API_BASE'], os.environ['BIRD_API_KEY'])
    if quota['total_granted'] != receipt['original_initial_quota']['total_granted']:
        raise ValueError('Quota grant changed; reconcile before dispatch.')
    if quota['total_available'] <= receipt['absolute_dispatch_floor']:
        raise ValueError('Original shared account-movement allowance exhausted.')
    memory = memory_status()
    if memory['free_physical'] < 4 * 1024 ** 3 or memory['free_commit'] < 8 * 1024 ** 3:
        raise ValueError('Insufficient memory headroom.')
    with (output / 'launch.json').open('x', encoding='utf-8') as handle:
        json.dump({'pid': os.getpid(), 'started_utc': now(), 'quota': quota,
                   'original_spend_usd': (receipt['original_initial_quota']['total_available'] - quota['total_available']) / 500000,
                   'memory': memory}, handle, indent=2)
    environment = {**os.environ, 'PYTHONUTF8': '1', 'PYTHONUNBUFFERED': '1',
        'DBT_SEND_ANONYMOUS_USAGE_STATS': 'false', 'DBT_VERSION_CHECK': 'false',
        'EXTRACTION_DEV_CAPTURE_REQUESTS': '1', 'EXTRACTION_DEV_CAPTURE_COMPLETIONS': '1'}
    with (output / 'controller.stdout.log').open('w', encoding='utf-8') as log:
        child = subprocess.Popen(expected, cwd=ROOT, env=environment, stdout=log, stderr=subprocess.STDOUT)
        prep.write(output / 'processes.json', {'supervisor_pid': os.getpid(), 'controller_pid': child.pid})
        next_resource_check = 0
        try:
            while child.poll() is None:
                launch.stop_dispatch_on_observed_budget(output)
                if time.monotonic() >= next_resource_check:
                    memory = memory_status()
                    prep.write(output / 'memory_status.json', {'checked_utc': now(), **memory})
                    if memory['free_physical'] < 1024 ** 3 or memory['free_commit'] < 2 * 1024 ** 3:
                        prep.write(output / 'resource_stop.json', {'checked_utc': now(), **memory,
                                   'automatic_restart': False, 'reason': 'local_memory_headroom'})
                        queue.terminate_tree(child)
                        break
                    summarize(output)
                    next_resource_check = time.monotonic() + 30
                time.sleep(1)
        finally:
            if child.poll() is None:
                queue.terminate_tree(child)
    prep.write(output / 'exit.json', {'finished_utc': now(), 'returncode': child.returncode,
                                    'automatic_restart': False})
    launch.close_accounting(output)
    report = summarize(output)
    # Closing this segment must never reset the original account movement.
    account_path = output / 'paid_controller/pilot_accounting.json'
    if account_path.exists():
        account = prep.read(account_path)
        final = account.get('final')
        if final and final['total_granted'] == receipt['original_initial_quota']['total_granted']:
            report['observed_account_delta_usd_all_segments'] = (
                receipt['original_initial_quota']['total_available'] - final['total_available']) / 500000
            report['remaining_balance_usd'] = final['total_available'] / 500000
            prep.write(output / 'combined_progress.json', report)
    print(json.dumps({key: value for key, value in report.items() if key != 'jobs'}), flush=True)
    return child.returncode


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run-models', action='store_true')
    parser.add_argument('--report-only', action='store_true')
    args = parser.parse_args()
    if args.report_only:
        print(json.dumps({k: v for k, v in summarize().items() if k != 'jobs'}))
    elif args.run_models:
        raise SystemExit(run())
    else:
        prepare()
