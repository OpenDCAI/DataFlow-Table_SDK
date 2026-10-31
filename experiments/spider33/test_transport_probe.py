"""The long-request diagnostic cannot increase paid request/token allowances."""

from pathlib import Path
from unittest.mock import patch

import pytest

import run_asana_transport_probe as probe


@pytest.fixture(autouse=True)
def restore_configuration():
    keys = ('TASK', 'ARMS', 'CONTEXT_PAIR', 'CONTEXT_MODE', 'PROJECT_HTTP_TIMEOUT',
            'MODULE_HTTP_TIMEOUT', 'EXTRA_RUNTIME_FILES', 'SMOKE_FILE', 'SMOKE_NODE')
    values = {key: getattr(probe.pair, key) for key in keys}
    yield
    for key, value in values.items():
        setattr(probe.pair, key, value)


def test_request_protection_changes_without_larger_step_or_output_budgets(tmp_path):
    output = probe.configure()
    command = probe.pair.command(tmp_path, 'contract_first')
    for flag, expected in {'--task-id': 'asana001', '--max-model-steps': '20',
            '--module-max-output-tokens': '8192', '--module-request-timeout-seconds': '600',
            '--project-request-timeout-seconds': '600', '--module-generation-mode': 'contract_first',
            '--module-context-mode': 'task_relevant', '--module-input-mode': 'all'}.items():
        assert command[command.index(flag) + 1] == expected
    assert output.name == 'asana_transport600_one_r1'
    assert probe.pair.EXTRA_RUNTIME_FILES == (Path(probe.__file__).resolve(),)


def test_short_timeout_proof_cannot_be_used_for_long_timeout_diagnostic(tmp_path):
    probe.configure()
    proof = {'ready_for_model': True, 'model_calls': 0, 'task_id': 'asana001', 'profile': 'enhanced',
        'transport_failure_policy': probe.pair.TRANSPORT_STOP_POLICY,
        'module_generation_policy': {'module_generation_mode': 'contract_first',
            'enhanced_context_mode': 'task_relevant', 'module_request_timeout_seconds': 180}}
    with patch.object(probe.pair, 'read', return_value=proof), \
         pytest.raises(ValueError, match='Native transport timeout'):
        probe.pair.check_proofs(tmp_path, probe.pair.ARMS)
    proof['module_generation_policy']['module_request_timeout_seconds'] = 600
    with patch.object(probe.pair, 'read', return_value=proof):
        probe.pair.check_proofs(tmp_path, probe.pair.ARMS)
