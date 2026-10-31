"""Bounded sequential follow-up; never restart the main queue or retry a model."""

import argparse
import ctypes
from ctypes import wintypes
import json
from pathlib import Path
import subprocess
import sys
import time

import launch_worklist_validation as launch
import prepare_worklist_validation as prep
import report_ordering_progress_audited as audit
import run_metric_index_pair as diagnostic

MAIN = prep.ROOT / 'runs/spider33_20261026/ordering_fixed62_r3_unstarted_r2'
OUTPUT = prep.ROOT / 'runs/spider33_20261027/ordering_finish_sequence_r1'


def process_live(pid):
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.OpenProcess(0x00100000 | 0x1000, False, int(pid))
    if not handle:
        error = ctypes.get_last_error()
        if error in (87, 1168):
            return False
        raise OSError(error, 'Cannot establish evaluation process liveness.')
    try:
        status = kernel.WaitForSingleObject(handle, 0)
        if status not in (0, 258):
            raise OSError('Unknown evaluation process wait status.')
        return status == 258
    finally:
        kernel.CloseHandle(handle)


def readiness(*, live, exit_receipt, progress, account_closed):
    if live:
        return 'wait_for_confirmed_live_main'
    if not exit_receipt or exit_receipt.get('returncode') != 0:
        return 'stop_main_failed_or_disappeared'
    if not progress or any(row['state'] in {'queued', 'running'} for row in progress['jobs']):
        return 'stop_main_not_fully_scanned'
    if progress.get('state') != 'completed':
        return 'stop_main_not_completed'
    if not account_closed:
        return 'stop_missing_account_closure'
    return 'ready_for_prepared_diagnostic'


def account_verified(account):
    initial, final = account.get('initial') or {}, account.get('final') or {}
    return (type(final.get('total_available')) is int and
            initial.get('total_granted') == final.get('total_granted') is not None and
            isinstance(account.get('observed_account_delta_usd'), (int, float)))


def run():
    if OUTPUT.exists():
        raise ValueError('One fresh sequencer required, not an automatic restart.')
    diagnostic.configure()
    if (diagnostic.OUTPUT / 'paid_execution').exists() or (diagnostic.OUTPUT / 'paid_authorization.json').exists():
        raise ValueError('The prepared diagnostic has already been launched.')
    pids = prep.read(MAIN / 'processes.json')
    if not any(process_live(pid) for pid in pids.values()):
        raise ValueError('Expected main process not confirmed live at sequencer start.')
    queue = launch.load('finish_sequence_queue', prep.SCRIPTS / 'run_spider2_module_paired.py')
    write = queue.write
    write(OUTPUT / 'plan.json', {
        'created_utc': audit.recovery.now(), 'main': str(MAIN), 'main_pids': pids,
        'diagnostic': str(diagnostic.OUTPUT), 'maximum_wait_seconds': 14400,
        'maximum_diagnostic_seconds': 4200, 'maximum_diagnostic_requests': 40,
        'observed_diagnostic_stop_usd': 2, 'automatic_retries': False,
        'main_queue_restart': False, 'historical_answers_merged': False,
        'authorization_source': 'active_goal_and_standing_small_diagnostic_permission',
        'script_sha256': prep.digest(Path(__file__)),
        'diagnostic_manifest_sha256': prep.digest(diagnostic.OUTPUT / 'manifest.json')})
    deadline = time.monotonic() + 14400
    while True:
        live = any(process_live(pid) for pid in pids.values())
        path = MAIN / 'paid_controller/progress.json'
        progress = prep.read(path) if path.is_file() else None
        exit_path = MAIN / 'exit.json'
        exit_receipt = prep.read(exit_path) if exit_path.is_file() else None
        account_path = MAIN / 'paid_controller/pilot_accounting.json'
        account_closed = account_path.is_file() and account_verified(prep.read(account_path))
        state = readiness(live=live, exit_receipt=exit_receipt, progress=progress, account_closed=account_closed)
        write(OUTPUT / 'progress.json', {'checked_utc': audit.recovery.now(), 'state': state,
            'main_process_live': live, 'main_returncode': exit_receipt.get('returncode') if exit_receipt else None,
            'diagnostic_started': False})
        if state == 'ready_for_prepared_diagnostic':
            break
        if not live or time.monotonic() > deadline:
            write(OUTPUT / 'exit.json', {'state': state if not live else 'main_wait_deadline',
                                      'finished_utc': audit.recovery.now(), 'diagnostic_started': False})
            return 1
        time.sleep(30)
    audit.collect()
    diagnostic.validate(diagnostic.OUTPUT, arms=('off', 'on'), spend_stop_usd=2)
    with (OUTPUT / 'diagnostic.stdout.log').open('w', encoding='utf-8') as log:
        process = subprocess.Popen([sys.executable, str(Path(diagnostic.__file__).resolve()), '--run-models'],
                                   cwd=prep.ROOT, stdout=log, stderr=subprocess.STDOUT)
        write(OUTPUT / 'progress.json', {'checked_utc': audit.recovery.now(),
            'state': 'diagnostic_running', 'diagnostic_pid': process.pid, 'diagnostic_started': True})
        try:
            returncode = process.wait(timeout=4200)
        except subprocess.TimeoutExpired:
            queue.terminate_tree(process)
            write(OUTPUT / 'exit.json', {'state': 'diagnostic_watchdog',
                'finished_utc': audit.recovery.now(), 'automatic_retry': False})
            return 1
    report_path = diagnostic.OUTPUT / 'paid_execution/report.json'
    report = prep.read(report_path) if report_path.is_file() else {}
    write(OUTPUT / 'exit.json', {'state': report.get('state', 'diagnostic_failed_before_report'),
        'returncode': returncode, 'finished_utc': audit.recovery.now(), 'automatic_retry': False,
        'jobs': [{key: row.get(key) for key in ('arm', 'state', 'score', 'requests_started')} for row in report.get('jobs', [])],
        'observed_diagnostic_account_delta_usd': report.get('observed_account_delta_usd')})
    return returncode


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run-after-main', action='store_true')
    args = parser.parse_args()
    if not args.run_after_main:
        parser.error('Use --run-after-main to schedule the one prepared bounded diagnostic.')
    raise SystemExit(run())
