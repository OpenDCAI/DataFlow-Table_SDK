import importlib.util
from pathlib import Path
from unittest.mock import patch

import pytest

path = Path(__file__).with_name('launch_provided_validation.py')
spec = importlib.util.spec_from_file_location('provided_validation_launch_test', path)
launch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(launch)


def option(args, name):
    return args[args.index(name) + 1]


def test_launch_preserves_authorized_budget_model_and_default_off_experiments():
    args = launch.command()
    assert option(args, '--workers') == '4'
    assert option(args, '--max-model-steps') == '20'
    assert option(args, '--maximum-spend-quota') == '10000000'
    assert option(args, '--quota-check-interval-seconds') == '60'
    assert option(args, '--minimum-remaining-quota') == '0'
    assert option(args, '--model') == 'claude-sonnet-5'
    assert option(args, '--module-candidate-mode') == 'off'
    assert option(args, '--module-plan-mode') == 'model'
    assert option(args, '--module-context-mode') == 'prefix'
    assert option(args, '--module-input-mode') == 'all'
    assert option(args, '--provided-completion-mode') == 'all_missing'
    assert option(args, '--module-provided-relation-mode') == 'initial_snapshot'
    assert option(args, '--scorer-timeout-seconds') == '360'
    assert '--run-models' in args
    assert '--resume' not in args


@pytest.mark.parametrize('exists', ['paid_launch.json', 'paid_controller'])
def test_used_authorization_refuses_before_config_or_api(tmp_path, monkeypatch, exists):
    monkeypatch.setattr(launch, 'PREPARED', tmp_path)
    monkeypatch.setattr(launch, 'OUTPUT', tmp_path / 'paid_controller')
    if exists.endswith('.json'):
        (tmp_path / exists).write_text('{}')
    else:
        (tmp_path / exists).mkdir()
    with patch.object(launch.runpy, 'run_path', side_effect=AssertionError('No credentials')):
        with pytest.raises(ValueError, match='already been used'):
            launch.main()
