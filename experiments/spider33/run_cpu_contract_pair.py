"""One prospective matched diagnostic with accounted shared20 CPU recovery."""

import argparse
import json
import subprocess

import run_contract_fragments_pair as metadata
from accounted_cpu_recovery import transport_failures
from run_cpu_contract_trial import policy

prep, pair = metadata.prep, metadata.pair
OUTPUT = prep.ROOT / 'runs/spider33_20261027/airbnb_contract_fragments_cpu_pair_r1'


def live_evaluations():
    root = str(prep.ROOT / 'runs').replace("'", "''")
    command = "$p=Get-CimInstance Win32_Process -ErrorAction Stop | Where-Object { $_.Name -match 'python' -and $_.CommandLine -like '*" + root + "*' }; @($p | Select-Object -ExpandProperty ProcessId) | ConvertTo-Json -Compress"
    result = subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', command],
        capture_output=True, text=True, check=True)
    return json.loads(result.stdout or '[]')


def configure():
    metadata.OUTPUT = OUTPUT
    metadata.configure()
    original, check = pair.command, pair.check_proofs

    def command(output, arm, *, preflight=False):
        args = original(output, arm, preflight=preflight)
        args[1] = str(metadata.DIRECTORY / 'run_cpu_contract_trial.py')
        return args

    def check_proofs(output, arms):
        check(output, arms)
        for arm in arms:
            if prep.read(output / 'preflight' / arm / 'preflight.json')['transport_failure_policy'] != policy():
                raise ValueError('Explicit shared20 CPU recovery policy must match in both arms')

    pair.command, pair.check_proofs, pair.transport_failures = command, check_proofs, transport_failures
    pair.EXTRA_RUNTIME_FILES += tuple(metadata.DIRECTORY / name for name in (
        'run_cpu_contract_pair.py', 'run_cpu_contract_trial.py', 'accounted_cpu_recovery.py',
        'cpu_overload_recovery_policy.py'))
    pair.EXTRA_RUNTIME_FILES += (prep.ROOT / 'packages/tableflow-bench/extraction/tests/test_accounted_cpu_recovery.py',)


def prepare():
    metadata.prepare()
    manifest = prep.read(OUTPUT / 'manifest.json')
    manifest.update(automatic_retries=True, whole_task_retries=False,
        transport_failure_policy=policy(), maximum_requests_total_including_retries=40,
        original_failed_diagnostic=str(prep.ROOT / 'runs/spider33_20261027/airbnb_contract_fragments_pair_r1'),
        interpretation='Fresh pair with declared transient-CPU retry in BOTH arms; not merged into any cohort score.')
    prep.write(OUTPUT / 'manifest.json', manifest)


def validate(output, *, arms, spend_stop_usd):
    manifest = prep.read(output / 'manifest.json')
    if (output.resolve() != OUTPUT.resolve() or tuple(arms) != ('off', 'on') or spend_stop_usd != 2
            or manifest['task_id'] != 'airbnb001' or manifest['maximum_requests_total'] != 40
            or manifest['maximum_requests_total_including_retries'] != 40
            or manifest['max_requests_per_arm'] != 20 or manifest['grace'] != 0
            or manifest['automatic_retries'] is not True or manifest['whole_task_retries']
            or manifest['automatic_expansion'] or manifest['transport_failure_policy'] != policy()
            or manifest['runtime_lock_sha256'] != prep.digest(output / 'runtime_lock.json')
            or (output / 'paid_execution').exists() or (output / 'trials').exists()
            or (output / 'paid_authorization.json').exists()):
        raise ValueError('One unused bounded prospective diagnostic required')
    for arm in arms:
        if (manifest['proof_sha256'][arm] != prep.digest(output / 'preflight' / arm / 'preflight.json')
                or manifest['arm_receipt_sha256'][arm] != prep.digest(output / 'preflight' / arm / 'contract_fragments_arm.json')
                or manifest['paid_commands_without_credentials'][arm] != pair.command(output, arm)):
            raise ValueError('Frozen command or proof changed')
    pair.check_proofs(output, arms)
    if pair.load_queue().runtime_lock_errors(prep.ROOT, prep.read(output / 'runtime_lock.json')):
        raise ValueError('Frozen runtime changed')
    if live_evaluations():
        raise ValueError('Existing evaluation is live; never overlap account windows')


def run():
    validate(OUTPUT, arms=pair.ARMS, spend_stop_usd=2)
    # The exclusive launch marker prevents two supervisors spending this plan.
    OUTPUT.mkdir(exist_ok=True)
    with (OUTPUT / 'launch_once.json').open('x', encoding='utf-8') as stream:
        json.dump({'scope': 'one fresh pair under standing goal permission',
                   'max_total_actual_requests': 40, 'observed_stop_usd': 2,
                   'whole_task_retry': False, 'automatic_expansion': False}, stream)
    pair.validate = validate
    try:
        pair.run(OUTPUT, arms=pair.ARMS, spend_stop_usd=2)
    finally:
        if (OUTPUT / 'paid_execution/report.json').exists():
            prep.write(OUTPUT / 'terminal_accounting_audit.json', metadata.reconcile(OUTPUT))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run-models', action='store_true')
    args = parser.parse_args()
    configure()
    run() if args.run_models else prepare()
