"""Offline fixed-cohort policy wiring; every test forbids billable work."""

import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest

import prepare_worklist_validation as preparation


def option(command, flag):
    return command[command.index(flag) + 1]


def queue_module():
    spec = importlib.util.spec_from_file_location('worklist_validation_queue',
        preparation.SCRIPTS / 'run_spider2_module_paired.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_cohort_plan_is_offline_and_preserves_successful_single_task_policy(tmp_path):
    command = preparation.command(tmp_path)
    expected = {'--workers': '4', '--max-model-steps': '20', '--module-max-output-tokens': '8192',
        '--module-request-timeout-seconds': '600', '--project-request-timeout-seconds': '600',
        '--module-context-mode': 'task_relevant', '--module-input-mode': 'all',
        '--module-generation-mode': 'contract_first', '--module-project-strategy': 'public_worklist_first',
        '--module-candidate-mode': 'off', '--module-quality-preset': 'profile', '--module-plan-mode': 'model',
        '--module-provided-relation-mode': 'initial_snapshot', '--provided-completion-mode': 'all_missing',
        '--watchdog-seconds': '1800', '--scorer-timeout-seconds': '360'}
    expected['--gold-self-match-timeout-seconds'] = '900'
    assert '--run-models' not in command
    assert '--resume' not in command
    for flag, value in expected.items():
        assert option(command, flag) == value


@pytest.mark.parametrize('phase', ['preflight', 'trial'])
def test_queue_forwards_worklist_policy_in_both_phases(tmp_path, phase):
    queue = queue_module()
    parent = preparation.command(tmp_path)
    args = {flag[2:].replace('-', '_'): parent[index + 1]
            for index, flag in enumerate(parent) if flag.startswith('--')}
    for key in ('control_source', 'enhanced_source', 'dbt_executable'):
        args[key] = Path(args[key])
    job = {'task_id': 'task', 'profile': 'enhanced', 'phase': phase}
    command = queue.trial_command(SimpleNamespace(**args), job, tmp_path, tmp_path / 'task__enhanced')
    for flag in ('--module-generation-mode', '--module-project-strategy', '--max-model-steps',
                 '--module-input-mode', '--module-request-timeout-seconds', '--gold-self-match-timeout-seconds'):
        assert option(command, flag) == option(parent, flag)
    assert ('--preflight' in command) == (phase == 'preflight')
    assert ('--preflight-proof' in command) == (phase == 'trial')


def valid_proof():
    return {'ready_for_model': True, 'task_id': 'task', 'profile': 'enhanced', 'model_calls': 0,
        'public_input_hashes': {}, 'transport_failure_policy': preparation.STOP_POLICY.copy(),
        'module_generation_policy': preparation.POLICY.copy(), 'project_request_timeout_seconds': 600,
        'gold_self_match_timeout_seconds': 900,
        'scorer_timeout_seconds': 360,
        'scorer_policy': {'duckdb_connection_threads': 1, 'official_comparison': 'unmodified'}}


@pytest.mark.parametrize('field,value', [('project_strategy', 'agent'), ('module_generation_mode', 'proposal'),
    ('effective_max_output_tokens', 1600), ('enhanced_context_mode', 'prefix'),
    ('module_request_timeout_seconds', 180)])
def test_old_or_different_policy_cannot_pass_new_offline_gate(field, value):
    proof = valid_proof()
    preparation.validate_proof(proof, 'task', {})
    proof['module_generation_policy'][field] = value
    with pytest.raises(ValueError, match='offline worklist proof'):
        preparation.validate_proof(proof, 'task', {})


def test_transport_policy_and_original_inputs_are_required():
    proof = valid_proof()
    proof['transport_failure_policy']['automatic_retry'] = True
    with pytest.raises(ValueError):
        preparation.validate_proof(proof, 'task', {})
    with pytest.raises(ValueError):
        preparation.validate_proof(valid_proof(), 'task', {'source.duckdb': 'original_hash'})


def test_offline_self_test_guard_does_not_expand_candidate_or_model_limits():
    queue = queue_module()
    args = SimpleNamespace(scorer_timeout_seconds=360, gold_self_match_timeout_seconds=900, watchdog_seconds=1800)
    assert queue.phase_timeout_seconds(args, 'preflight') == 1080
    assert queue.phase_timeout_seconds(args, 'trial') == 1800
    args.gold_self_match_timeout_seconds = None
    assert queue.phase_timeout_seconds(args, 'preflight') == 600
    proof = valid_proof()
    proof['gold_self_match_timeout_seconds'] = 360
    with pytest.raises(ValueError):
        preparation.validate_proof(proof, 'task', {})


def test_unsafe_strategy_combination_refused_before_reading_projects(tmp_path, monkeypatch):
    command = preparation.command(tmp_path)
    command[command.index('--module-generation-mode') + 1] = 'proposal'
    monkeypatch.setattr('sys.argv', command[1:])
    with pytest.raises(SystemExit) as error:
        queue_module().main()
    assert error.value.code == 2
    assert not (tmp_path / 'offline').exists()


def test_preparation_refuses_existing_directory_without_work_or_credentials(tmp_path, monkeypatch):
    monkeypatch.setattr(preparation, 'ROOT', tmp_path)
    output = tmp_path / 'runs/used'
    output.mkdir(parents=True)
    with pytest.raises(ValueError, match='never overwrite'):
        preparation.prepare(output)
