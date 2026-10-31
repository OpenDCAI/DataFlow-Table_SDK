"""One finite sequential diagnostic; no evaluation restart or retry policy."""

import argparse
from pathlib import Path
import subprocess
import sys
import time

from finish_ordering_then_probe import process_live
import run_contract_fragments_pair as diagnostic

OUTPUT = diagnostic.prep.ROOT / 'runs/spider33_20261027/contract_fragments_sequence_r1'


def ready(*, live, exit_receipt, progress, account):
    if live:
        return 'wait_for_live_recovery'
    if not exit_receipt or exit_receipt.get('returncode') != 0:
        return 'stop_recovery_failed_or_disappeared'
    if not progress or progress.get('state') != 'completed' or any(
            row['state'] in {'queued', 'running'} for row in progress['jobs']):
        return 'stop_recovery_not_fully_scanned'
    initial, final = (account or {}).get('initial') or {}, (account or {}).get('final') or {}
    if (type(final.get('total_available')) is not int
            or initial.get('total_granted') != final.get('total_granted')
            or initial.get('total_granted') is None
            or not isinstance((account or {}).get('observed_account_delta_usd'), (int, float))):
        return 'stop_recovery_account_not_verified'
    return 'ready'


def optional(path):
    return diagnostic.prep.read(path) if path.is_file() else None


def run(pid):
    diagnostic.configure()
    if not process_live(pid):
        raise ValueError('The expected recovery process must be confirmed live before waiting')
    OUTPUT.mkdir(parents=True, exist_ok=False)
    queue = diagnostic.pair.load_queue()
    queue.write(OUTPUT / 'plan.json', {
        'recovery_pid': pid, 'recovery': str(diagnostic.RECOVERY), 'diagnostic': str(diagnostic.OUTPUT),
        'maximum_wait_seconds': 1800, 'maximum_diagnostic_seconds': 4200,
        'maximum_diagnostic_requests': 40, 'observed_diagnostic_stop_usd': 2,
        'automatic_retry': False, 'automatic_restart': False, 'automatic_expansion': False,
        'historical_answers_merged': False, 'script_sha256': diagnostic.prep.digest(Path(__file__)),
        'diagnostic_manifest_sha256': diagnostic.prep.digest(diagnostic.OUTPUT / 'manifest.json')})
    deadline = time.monotonic() + 1800
    while True:
        live = process_live(pid)
        state = ready(live=live, exit_receipt=optional(diagnostic.RECOVERY / 'exit.json'),
            progress=optional(diagnostic.RECOVERY / 'paid_controller/progress.json'),
            account=optional(diagnostic.RECOVERY / 'paid_controller/pilot_accounting.json'))
        queue.write(OUTPUT / 'progress.json', {'state': state, 'recovery_live': live,
                                             'diagnostic_started': False})
        if state == 'ready':
            break
        if not live or time.monotonic() > deadline:
            queue.write(OUTPUT / 'exit.json', {'state': state if not live else 'wait_deadline',
                                              'diagnostic_started': False, 'returncode': 1})
            return 1
        time.sleep(30)
    diagnostic.validate(diagnostic.OUTPUT, arms=('off', 'on'), spend_stop_usd=2)
    with (OUTPUT / 'diagnostic.stdout.log').open('x', encoding='utf-8') as log:
        child = subprocess.Popen([sys.executable, str(Path(diagnostic.__file__)), '--run-models'],
            cwd=diagnostic.prep.ROOT, stdout=log, stderr=subprocess.STDOUT)
        queue.write(OUTPUT / 'progress.json', {'state': 'diagnostic_running', 'pid': child.pid,
                                             'diagnostic_started': True})
        try:
            code = child.wait(timeout=4200)
        except subprocess.TimeoutExpired:
            queue.terminate_tree(child)
            code = 1
    queue.write(OUTPUT / 'exit.json', {'state': 'diagnostic_closed',
                                      'diagnostic_started': True, 'returncode': code})
    return code


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--recovery-pid', type=int, required=True)
    parser.add_argument('--run-models', action='store_true', required=True)
    args = parser.parse_args()
    raise SystemExit(run(args.recovery_pid))
