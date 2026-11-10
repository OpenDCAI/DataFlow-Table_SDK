"""Model selection must not alter the frozen harness or dispatch before confirmation."""

import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT / 'experiments'))
import run_our_model_formal as entry


def plan(model):
    return {'model': model, 'shared_model_steps_per_task': 20,
            'trial_memory_limit_mib': 8192, 'active_benchmarks': ['spider']}


@pytest.mark.parametrize('model', entry.MODELS)
def test_explicit_agent_and_simulator_binding(model):
    assert entry.check_binding(plan(model), {'model': model, 'model_step_limit': 20},
                               {'model': model}) == model


@pytest.mark.parametrize('confirmation', [None, 'claude-sonnet-5'])
def test_route_mismatch_prevents_even_quota_setup(tmp_path, monkeypatch, confirmation):
    model = 'gpt-5.6-terra'
    entry.formal.write(tmp_path / 'manifest.json', plan(model))
    entry.formal.write(tmp_path / 'bird/runtime.json', {'model': model, 'model_step_limit': 20})
    monkeypatch.setattr(entry.formal.common, 'credentials', lambda: pytest.fail('No network setup'))
    with pytest.raises(ValueError, match='must match'):
        entry.run(tmp_path, confirmation)
    assert not (tmp_path / 'model-admission.lock').exists()


def test_simulator_cannot_silently_stay_on_claude():
    with pytest.raises(ValueError, match='must match'):
        entry.check_binding(plan('deepseek-v4-flash'),
                            {'model': 'claude-sonnet-5', 'model_step_limit': 20},
                            {'model': 'deepseek-v4-flash'})
    text = (ROOT / 'experiments/bird_interact/service_host.py').read_text(encoding='utf-8')
    assert 'claude-sonnet-5' not in text


def test_no_implicit_model_default():
    with pytest.raises(ValueError, match='explicit'):
        entry.validate_model(None)


def test_model_repeat_service_ports_do_not_reuse_prior_live_services():
    ports = []
    for model in entry.MODELS:
        for replicate in (1, 2, 3):
            selected = entry.service_ports(model, replicate)
            ports.extend(selected)
            ports.extend(port + 1 for port in selected)
    assert len(ports) == 72 and len(set(ports)) == 72


@pytest.mark.parametrize('model', entry.MODELS)
def test_actual_frozen_spider_worker_preserves_all_nonmodel_options(tmp_path, monkeypatch, model):
    entry.formal.write(tmp_path / 'manifest.json', plan(model))
    entry.formal.write(tmp_path / 'bird/runtime.json', {'model': model, 'model_step_limit': 20})
    entry.formal.write(tmp_path / 'route-confirmation.json', {'model': model})
    entry.formal.write(tmp_path / 'runtime_lock.json', {})
    monkeypatch.setattr(entry, 'verify_product', lambda root: None)
    monkeypatch.setattr(entry.os, 'environ', dict(entry.os.environ))
    monkeypatch.setattr(entry.formal.common, 'credentials', lambda: None)
    monkeypatch.setattr(entry.formal.common, 'MODEL', 'claude-sonnet-5')
    captured = []
    queue = SimpleNamespace(main=lambda: captured.append(list(sys.argv)))
    monkeypatch.setitem(sys.modules, 'run_ordering_queue', SimpleNamespace(configure=lambda: None, queue=queue))
    entry.worker(tmp_path, 'spider')
    args = captured[0]
    assert args[args.index('--model') + 1] == model
    expected = {'--workers': '4', '--max-model-steps': '20', '--module-max-output-tokens': '8192',
                '--module-request-timeout-seconds': '600', '--project-request-timeout-seconds': '600',
                '--watchdog-seconds': '1800', '--module-candidate-mode': 'off',
                '--module-plan-mode': 'model', '--module-generation-mode': 'contract_first',
                '--module-project-strategy': 'public_worklist_first', '--module-context-mode': 'task_relevant',
                '--module-input-mode': 'logical', '--module-provided-relation-mode': 'initial_snapshot',
                '--provided-completion-mode': 'all_missing'}
    assert all(args[args.index(key) + 1] == value for key, value in expected.items())
    assert entry.os.environ['TABLEFLOW_TRIAL_MEMORY_LIMIT_MIB'] == '8192'


@pytest.mark.parametrize('existing_limit', [None, 150])
def test_new_model_preparation_has_no_paid_request_and_keeps_product(tmp_path, monkeypatch, existing_limit):
    root = tmp_path / 'model-campaign/replicate-01'
    model = 'gpt-5.6-terra'
    fingerprint = {'tableflow/extraction/a.py': 'fixed'}
    if existing_limit is not None:
        entry.formal.write(root.parent / 'campaign.json', {
            'model': model, 'product_fingerprint': fingerprint,
            'opening_quota': {'total_used': 5, 'total_available': 90000000},
            'observed_stop_usd': existing_limit, 'reserve_usd': 20,
            'cross_replicate_answer_reuse': False, 'budget_authorization': 'earlier_explicit_limit'})
    monkeypatch.setattr(entry.repeats, 'source_fingerprint', lambda path: fingerprint)
    monkeypatch.setattr(entry.formal.common, 'MODEL', 'claude-sonnet-5')
    def fake_prepare(output):
        assert entry.formal.common.MODEL == model
        output.mkdir(parents=True)
        entry.formal.write(output / 'bird/runtime.json', {'model': 'claude-sonnet-5', 'model_step_limit': 20})
        entry.formal.write(output / 'bird_source/plan.json', {'model': 'claude-sonnet-5', 'jobs': ['fixed-task']})
        entry.formal.write(output / 'bird_source/freeze_hashes.json', {'plan.json': 'old'})
        entry.formal.write(output / 'runtime_lock.json', {})
        return {**plan(model), 'opening_quota': {'total_used': 0, 'total_available': 100000000}}
    monkeypatch.setattr(entry.formal, 'prepare', fake_prepare)
    monkeypatch.setattr(entry.formal, 'query_quota', lambda: pytest.fail('No real quota/model request'))
    result = entry.prepare(root, model, 1, ('spider',))
    assert result['model'] == model
    assert result['active_benchmarks'] == ['spider']
    assert entry.formal.common.MODEL == 'claude-sonnet-5'
    assert not (root / 'route-confirmation.json').exists()
    assert entry.formal.read(root / 'bird/runtime.json')['model'] == model
    assert entry.formal.read(root / 'bird_source/plan.json')['jobs'] == ['fixed-task']
    assert entry.formal.read(root / 'bird_source/freeze_hashes.json')['plan.json'] == entry.formal.digest(root / 'bird_source/plan.json')
    campaign = entry.formal.read(root.parent / 'campaign.json')
    assert campaign['product_fingerprint'] == fingerprint
    assert not campaign['cross_replicate_answer_reuse']
    expected_limit = 300 if existing_limit is None else existing_limit
    assert campaign['observed_stop_usd'] == result['observed_stop_usd'] == expected_limit
    assert entry.formal.read(root / 'bird/runtime.json')['observed_stop_usd'] == expected_limit
    assert campaign['reserve_usd'] == result['reserve_usd'] == 20
    assert campaign['opening_quota'] == result['opening_quota']
    if existing_limit is None:
        assert campaign['budget_authorization'] == entry.DEFAULT_BUDGET_AUTHORIZATION
    else:
        assert campaign['budget_authorization'] == 'earlier_explicit_limit'
        assert campaign['opening_quota']['total_used'] == 5


def test_changed_product_is_rejected_before_worker_dispatch(tmp_path, monkeypatch):
    monkeypatch.setattr(entry.repeats, 'source_fingerprint',
                        lambda path: {'file': 'changed' if path.is_relative_to(tmp_path) else 'reference'})
    with pytest.raises(ValueError, match='snapshots'):
        entry.verify_product(tmp_path)


@pytest.mark.parametrize('model', entry.MODELS)
def test_continuation_worker_keeps_the_original_model(tmp_path, monkeypatch, model):
    entry.formal.write(tmp_path / 'manifest.json', plan(model))
    entry.formal.write(tmp_path / 'route-confirmation.json', {'model': model})
    monkeypatch.setattr(entry.formal.common, 'MODEL', 'claude-sonnet-5')
    entry.recovery.bind_worker_model(tmp_path)
    assert entry.formal.common.MODEL == model


def test_continuation_worker_refuses_a_stale_other_model_route(tmp_path):
    entry.formal.write(tmp_path / 'manifest.json', plan('gpt-5.6-terra'))
    entry.formal.write(tmp_path / 'route-confirmation.json', {'model': 'deepseek-v4-flash'})
    with pytest.raises(ValueError, match='explicitly confirmed'):
        entry.recovery.bind_worker_model(tmp_path)


def test_missing_docker_server_does_not_admit_or_set_up_network(tmp_path, monkeypatch):
    p = plan('gpt-5.6-terra')
    p.update(active_benchmarks=['bird'], coordinator_sha256=entry.formal.digest(Path(entry.__file__)))
    entry.formal.write(tmp_path / 'manifest.json', p)
    entry.formal.write(tmp_path / 'bird/runtime.json', {'model': p['model'], 'model_step_limit': 20})
    entry.formal.write(tmp_path / 'progress.json', {'state': 'prepared'})
    entry.formal.write(tmp_path / 'runtime_lock.json', {})
    monkeypatch.setattr(entry, 'verify_product', lambda root: None)
    monkeypatch.setattr(entry.subprocess, 'run', lambda *a, **k: SimpleNamespace(returncode=1, stdout=''))
    monkeypatch.setattr(entry.formal.common, 'credentials', lambda: pytest.fail('No network setup'))
    with pytest.raises(RuntimeError, match='Docker Server'):
        entry.run(tmp_path, p['model'])
    assert not (tmp_path / 'model-admission.lock').exists()


def test_new_profile_requires_explicit_fresh_campaign_authorization(tmp_path):
    root = tmp_path / 'replicate-01'
    profile = {'source_commit': 'immutable', 'authorization_source': 'explicit_user_reply',
               'question_id': 'explicit-profile-reply', 'new_measurement_campaign': True}
    data = {'product_fingerprint': {'tableflow/extraction/example.py': 'expected'},
            'explicit_product_profile': profile}
    entry.formal.write(tmp_path / 'campaign.json', data)
    assert entry.accepted_product(root) == data['product_fingerprint']
    profile['new_measurement_campaign'] = False
    entry.formal.write(tmp_path / 'campaign.json', data)
    with pytest.raises(ValueError, match='authorized new product'):
        entry.accepted_product(root)
