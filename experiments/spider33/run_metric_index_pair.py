"""One matched diagnostic; paid mode refuses overlap with the fixed62 queue."""

import argparse
from pathlib import Path

import prepare_public_contract_pair as proofs
import prepare_worklist_validation as prep
import run_contract_pair as pair
from launch_public_contract_pair import reconcile
from resume_worklist_unstarted import active_original_processes

DIRECTORY = Path(__file__).resolve().parent
OUTPUT = prep.ROOT / 'runs/spider33_20261027/f1001_metric_index_pair_r1'


def configure():
    pair.TASK, pair.ARMS = 'f1001', ('off', 'on')
    pair.CONTEXT_PAIR, pair.CONTEXT_MODE = False, 'task_relevant'
    pair.PROJECT_STRATEGY = 'public_worklist_first'
    pair.PROJECT_HTTP_TIMEOUT = pair.MODULE_HTTP_TIMEOUT = 600
    pair.SMOKE_FILE = prep.ROOT / 'packages/tableflow-bench/extraction/tests/test_metric_index_context.py'
    pair.SMOKE_NODE = str(pair.SMOKE_FILE) + '::test_actual_entry_receives_index_and_unchanged_complete_source_once'
    pair.EXTRA_RUNTIME_FILES = tuple(DIRECTORY / name for name in (
        'run_metric_index_pair.py', 'run_metric_index_trial.py', 'worklist_metric_index_context.py',
        'supplied_metric_slices.py', 'worklist_calculation_context.py', 'worklist_materialized_dependencies.py',
        'worklist_declared_dependencies.py', 'declared_dependency_hints.py', 'build_declared_public_ancestors.py',
        'public_model_worklist.py', 'worklist_first_generator.py', 'prepare_worklist_validation.py',
        'prepare_public_contract_pair.py', 'launch_public_contract_pair.py', 'small_diagnostic_permission.json'))
    original = pair.command

    def command(output, arm, *, preflight=False):
        args = original(output, arm, preflight=preflight)
        args[1] = str(DIRECTORY / 'run_metric_index_trial.py')
        args[args.index('--module-input-mode') + 1] = 'logical'
        args[args.index('--module-generation-mode') + 1] = 'contract_first'
        args += ['--metric-index-arm', arm]
        return args

    def check_proofs(output, arms):
        if tuple(arms) != ('off', 'on'):
            raise ValueError('Exactly two fixed arms required.')
        checked = proofs.validate_proofs(output, task_id=pair.TASK)
        for arm, proof in zip(arms, checked):
            receipt = prep.read(output / 'preflight' / arm / 'metric_index_arm.json')
            if receipt != {'arm': arm, 'calculation_context_enabled': True,
                'ordering_context_enabled': True, 'metric_index_enabled': arm == 'on',
                'maximum_reference_characters': 6000, 'additional_model_allowance': 0,
                'shared_request_limit': 20, 'full_sql_retained': True}:
                raise ValueError('Diagnostic arm differs beyond the field index.')
            policy = proof['module_generation_policy']
            if policy['enhanced_input_mode'] != 'logical' or policy['module_generation_mode'] != 'contract_first':
                raise ValueError('Shared formal generation profile required.')

    pair.command, pair.check_proofs = command, check_proofs
    pair.write = pair.load_queue().write


def prepare():
    pair.prepare(OUTPUT, arms=pair.ARMS, spend_stop_usd=2)
    manifest = prep.read(OUTPUT / 'manifest.json')
    manifest.update(comparison_axis='bounded_metric_index_beside_complete_public_sql',
        maximum_requests_total=40, full_sql_retained=True, reference_character_budget=6000,
        calibration_task_not_cohort_accuracy=True, paid_not_launched=True,
        paid_commands_without_credentials={arm: pair.command(OUTPUT, arm) for arm in pair.ARMS},
        arm_receipt_sha256={arm: prep.digest(OUTPUT / 'preflight' / arm / 'metric_index_arm.json') for arm in pair.ARMS})
    prep.write(OUTPUT / 'manifest.json', manifest)


def validate(output, *, arms, spend_stop_usd):
    manifest = prep.read(output / 'manifest.json')
    if (output.resolve() != OUTPUT.resolve() or tuple(arms) != ('off', 'on') or spend_stop_usd != 2
            or manifest['task_id'] != 'f1001' or manifest['maximum_requests_total'] != 40
            or manifest['max_requests_per_arm'] != 20 or manifest['grace'] != 0
            or manifest['automatic_retries'] or manifest['automatic_expansion']
            or manifest['comparison_axis'] != 'bounded_metric_index_beside_complete_public_sql'
            or manifest['runtime_lock_sha256'] != prep.digest(output / 'runtime_lock.json')
            or (output / 'paid_execution').exists() or (output / 'trials').exists()):
        raise ValueError('One unused frozen metric-index diagnostic required.')
    for arm in arms:
        if (manifest['proof_sha256'][arm] != prep.digest(output / 'preflight' / arm / 'preflight.json')
                or manifest['arm_receipt_sha256'][arm] != prep.digest(output / 'preflight' / arm / 'metric_index_arm.json')
                or manifest['paid_commands_without_credentials'][arm] != pair.command(output, arm)):
            raise ValueError('Prepared public input proof or command changed.')
    pair.check_proofs(output, arms)
    if pair.load_queue().runtime_lock_errors(prep.ROOT, prep.read(output / 'runtime_lock.json')):
        raise ValueError('Frozen diagnostic runtime changed.')
    for name in ('ordering_fixed62_r3', 'ordering_fixed62_r3_unstarted_r1', 'ordering_fixed62_r3_unstarted_r2'):
        if active_original_processes(prep.ROOT / 'runs/spider33_20261026' / name):
            raise ValueError('The main validation is live; do not overlap spending or memory load.')


def run():
    validate(OUTPUT, arms=pair.ARMS, spend_stop_usd=2)
    prep.write(OUTPUT / 'paid_authorization.json', {'authorization_source': 'active_goal_and_standing_small_test_permission',
        'task_id': pair.TASK, 'max_model_requests_total': 40, 'observed_stop_usd': 2,
        'automatic_retry': False, 'automatic_expansion': False,
        'interpretation': 'Mechanism test only, never a replacement for a fixed62 outcome.'})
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
