"""One explicit circuit recovery after closed journals and fresh quota checks."""

import argparse
import contextlib
import io
import json
import os
from pathlib import Path
import re
import runpy
import shutil
import subprocess

from revise_response_transport import task_processes, validate_hashes
from run_comparison import quota
from runtime_common import audit, now, read, write


def validate_resume(config, progress, marker, accounting, balance):
    if progress.get('state') != 'stopped' or marker.get('reason') != 'three_consecutive_infrastructure_failures':
        raise ValueError('Only a terminal infrastructure circuit, not an auth/quota stop, is eligible')
    if len(config['task_ids']) != 300 or len(set(config['task_ids'])) != 300:
        raise ValueError('Original distinct fixed300 scope required')
    if accounting['unclosed'] or accounting['duplicate_ids']:
        raise ValueError('All prior requests need unique terminal receipts before recovery')
    spent = (config['opening_quota']['available_units'] - balance['available_units']) / 500000
    if spent >= config['observed_stop_usd'] or balance['available_usd'] <= config['reserve_usd']:
        raise ValueError('Original account stop or reserve reached; no allowance reset')


def main(run, label):
    if not re.fullmatch(r'[A-Za-z0-9_]{1,60}', label):
        raise ValueError('A short safe recovery label is required')
    destination = run / 'runtime_revisions' / label
    if destination.exists() or (run / 'coordinator.lock').exists() or task_processes(run):
        raise ValueError('Fresh recovery and no live task/coordinator admission lock required')
    escaped = str(run).replace("'", "''")
    check = ("@(Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" | Where-Object {"
        "$_.CommandLine -and $_.CommandLine.Contains('" + escaped + "') -and "
        "$_.CommandLine.Contains('run_comparison.py')}).Count")
    if int(subprocess.check_output(['powershell.exe', '-NoProfile', '-Command', check], text=True).strip()):
        raise ValueError('An owned coordinator process is still live')
    config, progress = read(run / 'runtime.json'), read(run / 'progress.json')
    marker = read(run / 'dispatch-stop.json')
    validate_hashes(run, read(run / 'runtime_hashes.json'))
    source = Path(config['source_root'])
    validate_hashes(source, read(source / 'freeze_hashes.json'))
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        runpy.run_path(str(Path(config['repo']) / 'config.local.py'))
    balance = quota()
    accounting = audit(run / 'trials')
    validate_resume(config, progress, marker, accounting, balance)
    destination.mkdir(parents=True)
    for name in ('runtime.json', 'runtime_hashes.json', 'progress.json', 'dispatch-stop.json'):
        shutil.copyfile(run / name, destination / name)
    write(destination / 'safety.json', {'time_utc': now(), 'fresh_balance': balance,
        'closed_accounting': accounting, 'paid_probe_calls': 0,
        'source_algorithms_changed': False, 'config_changed': False,
        'valid_results_retried': False, 'retries_and_spending_limits_reset': False,
        'automatic_recovery_loop': False,
        'scope': 'One user-requested continuation; quota health does not prove inference stability.'})
    # Preserve the exact circuit receipt before clearing only this verified stop.
    if read(run / 'dispatch-stop.json') != marker or (run / 'coordinator.lock').exists():
        raise ValueError('State changed during recovery; do not dispatch')
    (run / 'dispatch-stop.json').unlink()
    stdout, stderr = run / ('coordinator.' + label + '.stdout.log'), run / ('coordinator.' + label + '.stderr.log')
    command = [str(Path(config['repo']) / '.venv/Scripts/python.exe'), '-u',
               str(run / 'runtime/run_comparison.py'), '--output', str(run), '--resume']
    try:
        with stdout.open('x', encoding='utf-8') as out, stderr.open('x', encoding='utf-8') as err:
            process = subprocess.Popen(command, cwd=config['repo'], stdout=out, stderr=err,
                env={**os.environ, 'PYTHONUTF8': '1'}, creationflags=subprocess.CREATE_NO_WINDOW)
    except Exception:
        write(run / 'dispatch-stop.json', marker)
        raise
    write(destination / 'launch.json', {'time_utc': now(), 'pid': process.pid, 'command': command,
        'stdout': str(stdout), 'stderr': str(stderr)})
    print(json.dumps({'pid': process.pid, 'recovery': label, 'available_usd': balance['available_usd'],
                      'closed_requests': accounting['receipts'], 'unknown_usage': accounting['unknown_usage'],
                      'new_paid_probe_calls': 0}))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--run', type=Path, required=True)
    parser.add_argument('--label', required=True)
    args = parser.parse_args()
    main(args.run.resolve(), args.label)
