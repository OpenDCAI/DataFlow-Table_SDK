"""One-shot spending guard and exact candidate policy, without real calls."""

from unittest.mock import patch

import pytest

import launch_worklist_validation as launch


def option(command, flag):
    return command[command.index(flag) + 1]


def test_paid_command_keeps_frozen_candidate_and_adds_bounded_spending_only(tmp_path):
    command = launch.command(tmp_path)
    expected = {'--workers': '4', '--max-model-steps': '20', '--module-max-output-tokens': '8192',
        '--maximum-spend-quota': '10000000', '--minimum-remaining-quota': '25000000',
        '--quota-check-interval-seconds': '60', '--module-generation-mode': 'contract_first',
        '--module-project-strategy': 'public_worklist_first', '--module-context-mode': 'task_relevant',
        '--module-input-mode': 'all', '--module-candidate-mode': 'off',
        '--project-request-timeout-seconds': '600', '--module-request-timeout-seconds': '600'}
    for flag, value in expected.items():
        assert option(command, flag) == value
    assert option(command, '--output') == str(tmp_path / 'paid_controller')
    assert '--run-models' in command and '--resume' not in command


@pytest.mark.parametrize('consent,requests', [('old_consent', 1240), (launch.CONSENT_ID, 40),
                                          (launch.CONSENT_ID, 1241)])
def test_wrong_scope_refused_before_credentials(tmp_path, consent, requests):
    with patch.object(launch.runpy, 'run_path', side_effect=AssertionError('No credentials')):
        with pytest.raises(ValueError, match='fresh explicit'):
            launch.run(tmp_path, consent, requests)


@pytest.mark.parametrize('used', ['paid_launch.json', 'paid_controller'])
def test_used_grant_refused_before_credentials(tmp_path, monkeypatch, used):
    monkeypatch.setattr(launch, 'ROOT', tmp_path)
    output = tmp_path / 'runs/used'
    output.mkdir(parents=True)
    path = output / used
    if used.endswith('.json'):
        path.write_text('{}')
    else:
        path.mkdir()
    with patch.object(launch.runpy, 'run_path', side_effect=AssertionError('No credentials')):
        with pytest.raises(ValueError, match='already used'):
            launch.run(output, launch.CONSENT_ID, 1240)


def test_pending_offline_preparation_does_not_authorize_paid_work(tmp_path, monkeypatch):
    monkeypatch.setattr(launch, 'ROOT', tmp_path)
    output = tmp_path / 'runs/pending'
    launch.preparation.write(output / 'preparation.json', {'state': 'preparing'})
    with patch.object(launch.runpy, 'run_path', side_effect=AssertionError('No credentials')):
        with pytest.raises(ValueError, match='complete frozen offline'):
            launch.run(output, launch.CONSENT_ID, 1240)


def test_observed_spend_limit_stops_next_requests_and_preserves_prior_transport_stop(tmp_path):
    run = tmp_path / 'paid_controller'
    launch.preparation.write(run / 'progress.json', {'circuit_breaker': [{'reason': 'gateway_spend_limit'}],
        'jobs': [{'id': 'first', 'state': 'running', 'phase': 'trial'},
                 {'id': 'second', 'state': 'running', 'phase': 'trial'},
                 {'id': 'third', 'state': 'running', 'phase': 'preflight'}]})
    earlier = run / 'second/trial/stop-requested'
    launch.preparation.write(earlier, {'reason': 'original_transport_error'})
    assert launch.stop_dispatch_on_observed_budget(tmp_path) == ['first']
    assert launch.preparation.read(run / 'first/trial/stop-requested')['no_further_model_dispatch']
    assert launch.preparation.read(earlier)['reason'] == 'original_transport_error'
    assert not (run / 'third/trial/stop-requested').exists()


def test_no_early_model_cancellation_before_observed_budget_stop(tmp_path):
    launch.preparation.write(tmp_path / 'paid_controller/progress.json', {'circuit_breaker': [],
        'jobs': [{'id': 'task', 'state': 'running', 'phase': 'trial'}]})
    assert launch.stop_dispatch_on_observed_budget(tmp_path) == []
    assert not (tmp_path / 'paid_controller/task/trial/stop-requested').exists()


def test_same_grant_cannot_be_reused_in_a_different_directory(tmp_path, monkeypatch):
    monkeypatch.setattr(launch, 'ROOT', tmp_path)
    marker = launch.authorization_marker()
    launch.preparation.write(marker, {'output': 'a_different_prior_run'})
    with patch.object(launch.runpy, 'run_path', side_effect=AssertionError('No credentials')):
        with pytest.raises(ValueError, match='already used'):
            launch.run(tmp_path / 'runs/new', launch.CONSENT_ID, 1240)
