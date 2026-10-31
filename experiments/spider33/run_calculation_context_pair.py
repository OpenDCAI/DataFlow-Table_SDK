"""One predeclared two-arm full-workflow diagnostic under standing small-test permission."""

import argparse
from pathlib import Path
import re

import prepare_public_contract_pair as equal_proofs
import prepare_worklist_validation as prep
import run_contract_pair as pair
from launch_public_contract_pair import reconcile


def configure(task_id, ordering=False):
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,127}', task_id):
        raise ValueError('Literal public task required.')
    directory = Path(__file__).resolve().parent
    suffix = '_ordering_context_pair_r1' if ordering else '_calculation_context_pair_r2'
    output = prep.ROOT / ('runs/spider33_20261026/' + task_id + suffix)
    pair.ORDERING_CONTEXT = ordering
    pair.TASK, pair.ARMS = task_id, ('off', 'on')
    pair.CONTEXT_PAIR, pair.CONTEXT_MODE = False, 'task_relevant'
    pair.PROJECT_STRATEGY = 'public_worklist_first'
    pair.PROJECT_HTTP_TIMEOUT = pair.MODULE_HTTP_TIMEOUT = 600
    smoke = ('test_ordering_context.py', 'test_real_entry_receives_same_input_example_without_extra_calls') if ordering else (
        'test_calculation_context.py', 'test_real_entry_receives_only_advisory_complete_calculation_evidence')
    pair.SMOKE_FILE = prep.ROOT / 'packages/tableflow-bench/extraction/tests' / smoke[0]
    pair.SMOKE_NODE = str(pair.SMOKE_FILE) + '::' + smoke[1]
    pair.EXTRA_RUNTIME_FILES = tuple(directory / name for name in (
        'run_calculation_context_pair.py', 'run_calculation_context_trial.py', 'worklist_calculation_context.py',
        'worklist_materialized_dependencies.py', 'worklist_declared_dependencies.py', 'declared_dependency_hints.py',
        'build_declared_public_ancestors.py', 'public_model_worklist.py', 'worklist_first_generator.py',
        'prepare_worklist_validation.py', 'prepare_public_contract_pair.py', 'launch_public_contract_pair.py',
        'small_diagnostic_permission.json'))
    original = pair.command

    def command(path, arm, *, preflight=False):
        args = original(path, arm, preflight=preflight)
        args[1] = str(directory / 'run_calculation_context_trial.py')
        args[args.index('--module-input-mode') + 1] = 'logical'
        args[args.index('--module-generation-mode') + 1] = 'contract_first'
        return args + ['--calculation-context-arm', arm] + (['--ordering-context-pair'] if ordering else [])

    def proofs(path, arms):
        if tuple(arms) != ('off', 'on'):
            raise ValueError('Fixed pair required.')
        checked = equal_proofs.validate_proofs(path, task_id=task_id)
        for arm, proof in zip(arms, checked):
            policy = proof['module_generation_policy']
            receipt = prep.read(path / 'preflight' / arm / 'calculation_context_arm.json')
            if (policy['enhanced_input_mode'] != 'logical' or policy['module_generation_mode'] != 'contract_first'
                    or receipt['arm'] != arm or receipt['shared_request_limit'] != 20
                    or receipt['additional_model_allowance'] != 0):
                raise ValueError('Fixed paired generator configuration changed.')
            if ordering and (not receipt.get('calculation_context_enabled')
                    or receipt.get('ordering_context_enabled') != (arm == 'on')):
                raise ValueError('Both arms require the same calculation baseline; only ordering examples differ.')

    pair.command, pair.check_proofs = command, proofs
    return output


def prepare(output):
    pair.prepare(output, arms=pair.ARMS, spend_stop_usd=2)
    manifest = prep.read(output / 'manifest.json')
    manifest.update(comparison_axis='same_input_ordering_context' if pair.ORDERING_CONTEXT else 'bounded_related_calculation_context',
        reference_policy='At most one complete supplied SQL definition;6000-character selected list budget; no generated targets.',
        paid_commands_without_credentials={arm: pair.command(output, arm) for arm in pair.ARMS},
        arm_receipt_sha256={arm: prep.digest(output / 'preflight' / arm / 'calculation_context_arm.json') for arm in pair.ARMS},
        maximum_requests_total=40, original_usd20_grant_reset=False,
        approval_source='Standing user permission for inexpensive diagnostics; all attempts recorded.')
    prep.write(output / 'manifest.json', manifest)


def validate(output, *, arms, spend_stop_usd):
    manifest = prep.read(output / 'manifest.json')
    if (tuple(arms) != ('off', 'on') or spend_stop_usd != 2 or manifest['task_id'] != pair.TASK
            or manifest['arms'] != list(arms) or manifest['max_requests_per_arm'] != 20
            or manifest['observed_spend_stop_usd'] != 2 or (output / 'paid_execution').exists()
            or (output / 'trials').exists() or manifest['comparison_axis'] != (
                'same_input_ordering_context' if pair.ORDERING_CONTEXT else 'bounded_related_calculation_context')
            or manifest['maximum_requests_total'] != 40 or manifest['grace'] != 0
            or manifest['automatic_retries'] or manifest['automatic_expansion']
            or manifest['runtime_lock_sha256'] != prep.digest(output / 'runtime_lock.json')):
        raise ValueError('One unused frozen pair is required.')
    for arm in arms:
        if (manifest['proof_sha256'][arm] != prep.digest(output / 'preflight' / arm / 'preflight.json')
                or manifest['arm_receipt_sha256'][arm] != prep.digest(output / 'preflight' / arm / 'calculation_context_arm.json')
                or manifest['paid_commands_without_credentials'][arm] != pair.command(output, arm)):
            raise ValueError('Prepared command or proof changed.')
    pair.check_proofs(output, arms)
    if pair.load_queue().runtime_lock_errors(prep.ROOT, prep.read(output / 'runtime_lock.json')):
        raise ValueError('Frozen runtime changed.')


def run(output):
    validate(output, arms=pair.ARMS, spend_stop_usd=2)
    prep.write(output / 'paid_authorization.json', {'task_id': pair.TASK, 'arms': list(pair.ARMS),
        'approval_question_id': 'call_ff887a59b7a0451f8cba51bbf733ea15', 'standing_small_diagnostic_permission': True,
        'maximum_requests_total': 40, 'shared_requests_per_arm': 20, 'observed_spend_stop_usd': 2,
        'automatic_retry': False, 'automatic_expansion': False, 'original_usd20_grant_reset': False})
    pair.validate = validate
    try:
        pair.run(output, arms=pair.ARMS, spend_stop_usd=2)
    finally:
        if (output / 'paid_execution/report.json').exists():
            prep.write(output / 'terminal_accounting_audit.json', reconcile(output))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--task-id', required=True)
    parser.add_argument('--run-models', action='store_true')
    parser.add_argument('--ordering-context-pair', action='store_true')
    args = parser.parse_args()
    destination = configure(args.task_id, ordering=args.ordering_context_pair)
    run(destination) if args.run_models else prepare(destination)
