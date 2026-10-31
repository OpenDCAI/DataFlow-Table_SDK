"""Prepare one metadata-repair diagnostic; paid mode requires a quiet queue."""

import argparse
from pathlib import Path

import prepare_public_contract_pair as proofs
import prepare_worklist_validation as prep
import run_contract_pair as pair
from launch_public_contract_pair import reconcile
from resume_worklist_unstarted import active_original_processes

DIRECTORY = Path(__file__).resolve().parent
OUTPUT = prep.ROOT / 'runs/spider33_20261027/airbnb_contract_fragments_pair_r1'
RECOVERY = prep.ROOT / 'runs/spider33_20261027/ordering_fixed62_infra_once_r1'


def configure():
    pair.TASK, pair.ARMS = 'airbnb001', ('off', 'on')
    pair.CONTEXT_PAIR, pair.CONTEXT_MODE = False, 'task_relevant'
    pair.PROJECT_STRATEGY = 'public_worklist_first'
    pair.PROJECT_HTTP_TIMEOUT = pair.MODULE_HTTP_TIMEOUT = 600
    pair.SMOKE_FILE = prep.ROOT / 'packages/tableflow-bench/extraction/tests/test_public_contract_fragments.py'
    pair.SMOKE_NODE = str(pair.SMOKE_FILE) + '::test_actual_entry_receives_compatible_contract_without_extra_model_calls'
    pair.EXTRA_RUNTIME_FILES = tuple(DIRECTORY / name for name in (
        'run_contract_fragments_pair.py', 'run_contract_fragments_trial.py',
        'public_contract_fragments.py', 'worklist_contract_fragments.py',
        'worklist_calculation_context.py', 'worklist_materialized_dependencies.py',
        'worklist_declared_dependencies.py', 'declared_dependency_hints.py',
        'build_declared_public_ancestors.py', 'public_model_worklist.py',
        'worklist_first_generator.py', 'prepare_worklist_validation.py',
        'prepare_public_contract_pair.py', 'launch_public_contract_pair.py'))
    original = pair.command

    def command(output, arm, *, preflight=False):
        args = original(output, arm, preflight=preflight)
        args[1] = str(DIRECTORY / 'run_contract_fragments_trial.py')
        args[args.index('--module-input-mode') + 1] = 'logical'
        args[args.index('--module-generation-mode') + 1] = 'contract_first'
        return args + ['--contract-fragments-arm', arm]

    def check_proofs(output, arms):
        if tuple(arms) != ('off', 'on'):
            raise ValueError('Exactly one off/on pair required')
        checked = proofs.validate_proofs(output, task_id=pair.TASK)
        for arm, proof in zip(arms, checked):
            expected = {'arm': arm, 'shared_request_limit': 20,
                'calculation_context_enabled': True, 'ordering_context_enabled': True,
                'additional_model_allowance': 0, 'conflicts_abstain': True,
                'compatible_contract_fragments_enabled': arm == 'on'}
            if prep.read(output / 'preflight' / arm / 'contract_fragments_arm.json') != expected:
                raise ValueError('The resolver is the only permitted arm difference')
            policy = proof['module_generation_policy']
            if policy['enhanced_input_mode'] != 'logical' or policy['module_generation_mode'] != 'contract_first':
                raise ValueError('Shared formal profile required')

    pair.command, pair.check_proofs = command, check_proofs
    pair.write = pair.load_queue().write


def prepare():
    pair.prepare(OUTPUT, arms=pair.ARMS, spend_stop_usd=2)
    manifest = prep.read(OUTPUT / 'manifest.json')
    manifest.update(comparison_axis='compatible_public_metadata_fragments_only',
        calibration_task_not_cohort_accuracy=True, paid_not_launched=True,
        paid_commands_without_credentials={arm: pair.command(OUTPUT, arm) for arm in pair.ARMS},
        arm_receipt_sha256={arm: prep.digest(OUTPUT / 'preflight' / arm / 'contract_fragments_arm.json') for arm in pair.ARMS})
    prep.write(OUTPUT / 'manifest.json', manifest)


def validate(output, *, arms, spend_stop_usd):
    manifest = prep.read(output / 'manifest.json')
    if (output.resolve() != OUTPUT.resolve() or tuple(arms) != ('off', 'on') or spend_stop_usd != 2
            or manifest['task_id'] != 'airbnb001' or manifest['maximum_requests_total'] != 40
            or manifest['max_requests_per_arm'] != 20 or manifest['grace'] != 0
            or manifest['automatic_retries'] or manifest['automatic_expansion']
            or manifest['comparison_axis'] != 'compatible_public_metadata_fragments_only'
            or manifest['runtime_lock_sha256'] != prep.digest(output / 'runtime_lock.json')
            or (output / 'paid_execution').exists() or (output / 'trials').exists()):
        raise ValueError('One unused frozen diagnostic required')
    for arm in arms:
        if (manifest['proof_sha256'][arm] != prep.digest(output / 'preflight' / arm / 'preflight.json')
                or manifest['arm_receipt_sha256'][arm] != prep.digest(output / 'preflight' / arm / 'contract_fragments_arm.json')
                or manifest['paid_commands_without_credentials'][arm] != pair.command(output, arm)):
            raise ValueError('Prepared proof or command changed')
    pair.check_proofs(output, arms)
    if pair.load_queue().runtime_lock_errors(prep.ROOT, prep.read(output / 'runtime_lock.json')):
        raise ValueError('Frozen runtime changed')
    stages = [RECOVERY, *[prep.ROOT / 'runs/spider33_20261026' / name for name in (
        'ordering_fixed62_r3', 'ordering_fixed62_r3_unstarted_r1', 'ordering_fixed62_r3_unstarted_r2')]]
    if any(active_original_processes(stage) for stage in stages):
        raise ValueError('An existing evaluation is live; do not overlap spend windows')
    account = prep.read(RECOVERY / 'paid_controller/pilot_accounting.json')
    if not isinstance(account.get('observed_account_delta_usd'), (int, float)):
        raise ValueError('Recovery accounting must close first')


def run():
    validate(OUTPUT, arms=pair.ARMS, spend_stop_usd=2)
    prep.write(OUTPUT / 'paid_authorization.json', {
        'authorization_source': 'active_goal_and_standing_small_diagnostic_permission',
        'max_model_requests_total': 40, 'observed_stop_usd': 2,
        'automatic_retry': False, 'automatic_expansion': False,
        'interpretation': 'Known-failure mechanism pair, never merged into a cohort score'})
    pair.validate = validate
    try:
        pair.run(OUTPUT, arms=pair.ARMS, spend_stop_usd=2)
    finally:
        if (OUTPUT / 'paid_execution/report.json').is_file():
            prep.write(OUTPUT / 'terminal_accounting_audit.json', reconcile(OUTPUT))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run-models', action='store_true')
    args = parser.parse_args()
    configure()
    run() if args.run_models else prepare()
