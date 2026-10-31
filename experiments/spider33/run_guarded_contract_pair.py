"""One new matched diagnostic with explicit shared execution/account guards."""

import argparse

import run_cpu_contract_pair as cpu
from run_guarded_cpu_trial import BUDGET, policy

OUTPUT = cpu.prep.ROOT / 'runs/spider33_20261027/airbnb_guarded_contract_pair_r1'


def configure():
    cpu.OUTPUT, cpu.policy = OUTPUT, policy
    cpu.configure()
    pair = cpu.pair
    original, check = pair.command, pair.check_proofs

    def command(output, arm, *, preflight=False):
        args = original(output, arm, preflight=preflight)
        args[1] = str(cpu.metadata.DIRECTORY / 'run_guarded_cpu_trial.py')
        return args

    def proofs(output, arms):
        check(output, arms)
        for arm in arms:
            proof = cpu.prep.read(output / 'preflight' / arm / 'preflight.json')
            if proof['module_generation_policy']['native_execution_budget'] != BUDGET:
                raise ValueError('Same explicit native execution budget required in both arms')

    pair.command, pair.check_proofs = command, proofs
    pair.QUOTA_READ_RETRY_DELAYS = (60, 120)
    pair.QUOTA_CHECK_INTERVAL_SECONDS = 120
    pair.EXTRA_RUNTIME_FILES += tuple(cpu.metadata.DIRECTORY / name for name in (
        'run_guarded_contract_pair.py', 'run_guarded_cpu_trial.py', 'quota_read_recovery.py'))
    pair.EXTRA_RUNTIME_FILES += tuple(cpu.prep.ROOT / 'packages/tableflow-bench/extraction/tests' / name
        for name in ('test_native_execution_budget.py', 'test_quota_read_recovery.py'))


def prepare():
    cpu.prepare()
    manifest = cpu.prep.read(OUTPUT / 'manifest.json')
    manifest.update(native_execution_budget=BUDGET, quota_read_retry_seconds=[60, 120],
        local_sql_budget_is_not_model_request_deadline=True,
        interrupted_predecessor=str(cpu.prep.ROOT / 'runs/spider33_20261027/airbnb_contract_fragments_cpu_pair_r1'))
    cpu.prep.write(OUTPUT / 'manifest.json', manifest)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run-models', action='store_true')
    args = parser.parse_args()
    configure()
    cpu.run() if args.run_models else prepare()
