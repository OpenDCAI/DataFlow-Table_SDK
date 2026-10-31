"""Opt-in trial loading and frozen policy, never a real model invocation."""

import importlib.util
from pathlib import Path
from unittest.mock import patch

import pytest

import run_greenhouse_worklist_probe as probe
from worklist_first_generator import WorklistFirstGenerator
from extraction.spider2_dbt.module_adapter import ModuleDbtGenerator


@pytest.fixture(autouse=True)
def isolated_configuration():
    keys = ('TASK', 'ARMS', 'CONTEXT_PAIR', 'CONTEXT_MODE', 'PROJECT_STRATEGY', 'PROJECT_HTTP_TIMEOUT',
            'MODULE_HTTP_TIMEOUT', 'EXTRA_RUNTIME_FILES', 'SMOKE_FILE', 'SMOKE_NODE')
    saved = {key: getattr(probe.pair, key) for key in keys}
    yield
    for key, value in saved.items():
        setattr(probe.pair, key, value)


def trial_module():
    path = probe.pair.SCRIPTS / 'run_spider2_module_trial.py'
    spec = importlib.util.spec_from_file_location('worklist_probe_trial', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_explicit_strategy_keeps_default_generator_unchanged():
    trial = trial_module()
    assert trial.project_generator_type('agent') is ModuleDbtGenerator
    assert trial.project_generator_type('public_worklist_first') is WorklistFirstGenerator
    with pytest.raises(ValueError, match='Unknown isolated'):
        trial.project_generator_type('unknown')


def test_missing_output_probe_is_one_frozen_shared20_task(tmp_path):
    destination = probe.configure()
    command = probe.pair.command(tmp_path, 'contract_first')
    expected = {'--task-id': 'greenhouse001', '--module-project-strategy': 'public_worklist_first',
        '--max-model-steps': '20', '--module-max-output-tokens': '8192',
        '--module-generation-mode': 'contract_first', '--module-context-mode': 'task_relevant',
        '--module-request-timeout-seconds': '600', '--module-input-mode': 'all'}
    for flag, value in expected.items():
        assert command[command.index(flag) + 1] == value
    assert destination.name == 'greenhouse_worklist_first_one_r1'
    assert len(probe.pair.ARMS) == 1 and len(probe.pair.EXTRA_RUNTIME_FILES) == 3


def test_normal_strategy_proof_cannot_authorize_worklist(tmp_path):
    probe.configure()
    proof = {'transport_failure_policy': probe.pair.TRANSPORT_STOP_POLICY,
        'module_generation_policy': {'module_request_timeout_seconds': 600, 'project_strategy': 'agent'}}
    with patch.object(probe.pair, 'read', return_value=proof), \
         pytest.raises(ValueError, match='Project strategy'):
        probe.pair.check_proofs(tmp_path, probe.pair.ARMS)


def test_worklist_with_proposal_mode_fails_before_preflight_or_credentials(tmp_path):
    trial = trial_module()
    probe.configure()
    command = probe.pair.command(tmp_path, 'contract_first')
    command[command.index('--module-generation-mode') + 1] = 'proposal'
    with patch('sys.argv', command[1:]), pytest.raises(SystemExit) as failure:
        trial.main()
    assert failure.value.code == 2
    assert not (tmp_path / 'trials').exists()
