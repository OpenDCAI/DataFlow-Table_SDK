import copy
import importlib.util
import json
from pathlib import Path
from unittest.mock import patch

import pytest


path = Path(__file__).with_name('run_contract_pair.py')
spec = importlib.util.spec_from_file_location('contract_pair_test', path)
pair = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pair)


def test_two_commands_change_only_mode_and_output_proof_paths(tmp_path):
    commands = [pair.command(tmp_path, arm) for arm in pair.ARMS]
    for command, arm in zip(commands, pair.ARMS):
        for flag, expected in {'--task-id': 'netflix001', '--profile': 'enhanced',
                '--max-model-steps': '20', '--module-generation-mode': arm,
                '--module-input-mode': 'all', '--module-plan-mode': 'model',
                '--module-candidate-mode': 'off', '--module-max-output-tokens': '8192'}.items():
            assert command[command.index(flag) + 1] == expected
        for flag in ('--output', '--preflight-proof', '--module-generation-mode'):
            command[command.index(flag) + 1] = 'declared-arm-difference'
    assert commands[0] == commands[1]


def test_context_pair_changes_only_retrieval_not_generation_budget_or_input(tmp_path, monkeypatch):
    monkeypatch.setattr(pair, 'TASK', 'shopify002')
    monkeypatch.setattr(pair, 'ARMS', ('prefix', 'task_relevant'))
    monkeypatch.setattr(pair, 'CONTEXT_PAIR', True)
    monkeypatch.setattr(pair, 'PROJECT_HTTP_TIMEOUT', 180)
    commands = [pair.command(tmp_path, arm) for arm in pair.ARMS]
    for command, arm in zip(commands, pair.ARMS):
        for flag, value in {'--task-id': 'shopify002', '--max-model-steps': '20',
                '--module-generation-mode': 'proposal', '--module-context-mode': arm,
                '--module-input-mode': 'all', '--project-request-timeout-seconds': '180'}.items():
            assert command[command.index(flag) + 1] == value
        for flag in ('--output', '--preflight-proof', '--module-context-mode'):
            command[command.index(flag) + 1] = 'declared-arm-difference'
    assert commands[0] == commands[1]


def test_context_pair_compares_actual_preflight_policy_keys(monkeypatch):
    monkeypatch.setattr(pair, 'ARMS', ('task_relevant', 'prefix'))
    monkeypatch.setattr(pair, 'CONTEXT_PAIR', True)
    proofs = [{'ready_for_model': True, 'model_calls': 0,
               'module_generation_policy': {'module_generation_mode': 'proposal',
                   'enhanced_context_mode': arm, 'enhanced_input_mode': 'all'}} for arm in pair.ARMS]
    pair.compare_proofs(*proofs)
    proofs[1]['module_generation_policy']['enhanced_input_mode'] = 'logical'
    with pytest.raises(ValueError, match='beyond the declared mode'):
        pair.compare_proofs(*proofs)


def test_public_interface_one_keeps_contract_route_and_frozen_shared20(tmp_path, monkeypatch):
    monkeypatch.setattr(pair, 'TASK', 'asana001')
    monkeypatch.setattr(pair, 'ARMS', ('contract_first',))
    monkeypatch.setattr(pair, 'CONTEXT_MODE', 'task_relevant')
    monkeypatch.setattr(pair, 'PROJECT_HTTP_TIMEOUT', 180)
    command = pair.command(tmp_path, 'contract_first')
    for flag, value in {'--task-id': 'asana001', '--max-model-steps': '20',
            '--module-generation-mode': 'contract_first', '--module-context-mode': 'task_relevant',
            '--module-input-mode': 'all', '--project-request-timeout-seconds': '180'}.items():
        assert command[command.index(flag) + 1] == value
    proof = {'ready_for_model': True, 'model_calls': 0, 'task_id': 'asana001', 'profile': 'enhanced',
             'transport_failure_policy': pair.TRANSPORT_STOP_POLICY,
             'module_generation_policy': {'module_generation_mode': 'contract_first',
                                           'module_request_timeout_seconds': 180,
                                           'enhanced_context_mode': 'task_relevant'}}
    monkeypatch.setattr(pair, 'read', lambda path: proof)
    pair.check_proofs(tmp_path, pair.ARMS)
    proof['module_generation_policy']['enhanced_context_mode'] = 'prefix'
    with pytest.raises(ValueError, match='complete offline candidate gate'):
        pair.check_proofs(tmp_path, pair.ARMS)


def test_transfer_pair_has_same_shared_steps_and_transport_protection(tmp_path, monkeypatch):
    monkeypatch.setattr(pair, 'TASK', 'google_play001')
    monkeypatch.setattr(pair, 'ARMS', ('contract_first', 'proposal'))
    monkeypatch.setattr(pair, 'PROJECT_HTTP_TIMEOUT', 180)
    commands = [pair.command(tmp_path, arm) for arm in pair.ARMS]
    for command in commands:
        assert command[command.index('--task-id') + 1] == 'google_play001'
        assert command[command.index('--project-request-timeout-seconds') + 1] == '180'
        assert command[command.index('--max-model-steps') + 1] == '20'
        for flag in ('--output', '--preflight-proof', '--module-generation-mode'):
            command[command.index(flag) + 1] = 'declared-arm-difference'
    assert commands[0] == commands[1]


def test_writeback_one_retains_shared20_and_all_original_inputs(tmp_path, monkeypatch):
    monkeypatch.setattr(pair, 'TASK', 'f1001')
    monkeypatch.setattr(pair, 'ARMS', ('proposal',))
    monkeypatch.setattr(pair, 'PROJECT_HTTP_TIMEOUT', 180)
    pair.check_arms(('proposal',))
    command = pair.command(tmp_path, 'proposal')
    assert command[command.index('--task-id') + 1] == 'f1001'
    assert command[command.index('--module-generation-mode') + 1] == 'proposal'
    assert command[command.index('--max-model-steps') + 1] == '20'
    assert command[command.index('--module-input-mode') + 1] == 'all'
    assert command[command.index('--project-request-timeout-seconds') + 1] == '180'


def test_pair_rejects_changed_inputs_and_undeclared_policy():
    left = {'ready_for_model': True, 'model_calls': 0, 'public_input_hashes': {'source': 'hash'},
            'module_generation_policy': {'module_generation_mode': 'proposal', 'inputs': 'all'}}
    right = copy.deepcopy(left)
    right['module_generation_policy']['module_generation_mode'] = 'contract_first'
    pair.compare_proofs(left, right)
    right['public_input_hashes']['source'] = 'changed'
    with pytest.raises(ValueError, match='paired input'):
        pair.compare_proofs(left, right)
    right['public_input_hashes'] = left['public_input_hashes']
    right['module_generation_policy']['inputs'] = 'different'
    with pytest.raises(ValueError, match='Generation policy'):
        pair.compare_proofs(left, right)


def test_used_diagnostic_rejected_before_credentials_or_quota(tmp_path):
    (tmp_path / 'paid_execution').mkdir()
    with patch.object(pair.runpy, 'run_path', side_effect=AssertionError('No credentials')), \
         patch.object(pair, 'load_queue', side_effect=AssertionError('No gateway')), \
         pytest.raises(ValueError, match='already used'):
        pair.run(tmp_path)


def test_candidate_only_policy_has_one_fresh_mode_and_no_unbounded_arms():
    pair.check_arms(('contract_first',))
    with pytest.raises(ValueError, match='fixed pair'):
        pair.check_arms(('contract_first', 'contract_first'))
    with pytest.raises(ValueError, match='fixed pair'):
        pair.check_arms(('proposal',))


def test_single_gate_requires_complete_correct_mode_before_live_work(tmp_path):
    proof = {'model_calls': 0, 'ready_for_model': True, 'task_id': 'netflix001', 'profile': 'enhanced',
        'transport_failure_policy': pair.TRANSPORT_STOP_POLICY,
        'module_generation_policy': {'module_generation_mode': 'contract_first', 'enhanced_context_mode': 'prefix',
                                     'module_request_timeout_seconds': 180}}
    gate = tmp_path / 'preflight/contract_first/preflight.json'
    gate.parent.mkdir(parents=True)
    gate.write_text(json.dumps(proof))
    pair.check_proofs(tmp_path, ('contract_first',))
    proof['module_generation_policy']['module_generation_mode'] = 'proposal'
    gate.write_text(json.dumps(proof))
    with pytest.raises(ValueError, match='candidate gate'):
        pair.check_proofs(tmp_path, ('contract_first',))


def test_missing_transport_receipt_fails_before_any_api_work(tmp_path, monkeypatch):
    monkeypatch.setattr(pair, 'read', lambda path: {'ready_for_model': True, 'model_calls': 0})
    with patch.object(pair, 'load_queue', side_effect=AssertionError('No gateway')), \
         patch.object(pair.runpy, 'run_path', side_effect=AssertionError('No credentials')), \
         pytest.raises(ValueError, match='transport stop policy'):
        pair.check_proofs(tmp_path, ('contract_first',))


def test_local_repair_revision_cannot_retry_a_billable_attempt(tmp_path):
    report = tmp_path / 'paid_execution/report.json'
    report.parent.mkdir()
    failure = {'jobs': [{'requests_started': 0, 'requests_completed': 0, 'returncode': 1}],
               'observed_account_delta_usd': 0}
    report.write_text(json.dumps(failure))
    stderr = tmp_path / 'trials/contract_first/stderr.log'
    stderr.parent.mkdir(parents=True)
    stderr.write_text("TypeError: 'set' object is not a mapping")
    pair.verify_zero_call_repair(tmp_path)
    failure['jobs'][0]['requests_started'] = 1
    report.write_text(json.dumps(failure))
    with pytest.raises(ValueError, match='zero-call'):
        pair.verify_zero_call_repair(tmp_path)


def test_candidate_without_real_loop_smoke_is_rejected_before_api(tmp_path):
    lock = tmp_path / 'runtime_lock.json'
    lock.write_text('{}')
    (tmp_path / 'manifest.json').write_text(json.dumps({
        'task_id': 'netflix001', 'arms': ['contract_first'], 'preflight_ready': True,
        'maximum_requests_total': 20, 'observed_spend_stop_usd': 1,
        'project_transport_timeout_seconds': 90,
        'runtime_lock_sha256': pair.digest(lock)}))
    with patch.object(pair.runpy, 'run_path', side_effect=AssertionError('No credentials')), \
         patch.object(pair, 'load_queue', side_effect=AssertionError('No gateway')), \
         pytest.raises(ValueError, match='real offline task loop'):
        pair.run(tmp_path, arms=('contract_first',), spend_stop_usd=1)


@pytest.mark.parametrize('extra', [
    ['--module-input-mode', 'logical'], ['--module-plan-mode', 'compiled_first'],
    ['--profile', 'control'], ['--max-model-steps', '21'],
])
def test_invalid_trial_mode_fails_before_preflight_or_credentials(tmp_path, extra):
    trial_path = pair.SCRIPTS / 'run_spider2_module_trial.py'
    loader = importlib.util.spec_from_file_location('invalid_contract_trial', trial_path)
    trial = importlib.util.module_from_spec(loader)
    loader.loader.exec_module(trial)
    argv = pair.command(tmp_path, 'contract_first')
    for key, value in zip(extra[::2], extra[1::2]):
        argv[argv.index(key) + 1] = value
    with patch('sys.argv', argv[1:]), pytest.raises(SystemExit) as error:
        trial.main()
    assert error.value.code == 2
    assert not (tmp_path / 'trials').exists()
