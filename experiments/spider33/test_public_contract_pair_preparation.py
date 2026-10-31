import pytest

from prepare_public_contract_pair import command, validate_task
from run_public_contract_trial import generator_type
from worklist_first_generator import WorklistFirstGenerator
from worklist_public_output_contracts import PublicOutputContractWorklistGenerator


def test_factory_selects_only_the_declared_contract_axis():
    assert generator_type('public_worklist_first', 'off') is WorklistFirstGenerator
    assert generator_type('public_worklist_first', 'on') is PublicOutputContractWorklistGenerator
    with pytest.raises(ValueError):
        generator_type('agent', 'on')


def test_both_commands_use_the_same_shared_budget_inputs_and_timeout(tmp_path):
    left, right = (command(tmp_path, arm) for arm in ('off', 'on'))
    for args in (left, right):
        assert args[args.index('--max-model-steps') + 1] == '20'
        assert args[args.index('--module-generation-mode') + 1] == 'contract_first'
        assert args[args.index('--module-request-timeout-seconds') + 1] == '600'
        assert args[args.index('--task-id') + 1] == 'pendo001'
        assert '--preflight' in args
    changed = [index for index, (a, b) in enumerate(zip(left, right)) if a != b]
    assert changed == [left.index('--public-contract-arm') + 1, left.index('--output') + 1]
    paid = command(tmp_path, 'on', preflight=False)
    assert '--preflight' not in paid and '--preflight-proof' in paid
    with pytest.raises(ValueError):
        command(tmp_path, 'unknown')


def test_explicit_task_is_symmetric_without_changing_the_historical_default(tmp_path):
    for arm in ('off', 'on'):
        args = command(tmp_path, arm, task_id='synthea001')
        assert args[args.index('--task-id') + 1] == 'synthea001'
        assert args[args.index('--max-model-steps') + 1] == '20'
    default = command(tmp_path, 'off')
    assert default[default.index('--task-id') + 1] == 'pendo001'


@pytest.mark.parametrize('task_id', ['../pendo001', 'missing_task', '', 'pendo001/models', None])
def test_task_path_or_missing_inputs_are_not_accepted(task_id):
    with pytest.raises(ValueError):
        validate_task(task_id)
