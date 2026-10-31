import importlib.util
import json
from pathlib import Path
import sys

import pytest
import requests


ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT / 'experiments/bird_interact'))
from runtime_common import AccountedTransport, ModelBudgetExceeded, audit, completion_body, write
from runtime_common import append
from agent_job import make_client, require_simulator_healthy
from run_comparison import canonical, pending_arms
import run_comparison as coordinator


def response(status=200, body=None):
    result = requests.Response()
    result.status_code = status
    result._content = json.dumps(body or {'model': 'test', 'choices': [{'message': {'content': '{}'}}],
                                        'usage': {'prompt_tokens': 10, 'completion_tokens': 2}}).encode()
    return result


def test_request_cap_covers_every_attempt(tmp_path):
    transport = AccountedTransport(tmp_path / 'agent', tmp_path, 'https://invalid', 'not-real', 'agent', 20, 'task', 'arm')
    calls = []
    transport.original_request = lambda *args, **kwargs: calls.append(kwargs) or response()
    for _ in range(20):
        transport.call({'model': 'test', 'max_tokens': 1200})
    with pytest.raises(ModelBudgetExceeded):
        transport.call({'model': 'test'})
    assert len(calls) == 20
    assert all(call['json']['max_tokens'] == 4000 for call in calls)
    report = audit(tmp_path)
    assert report['starts'] == report['receipts'] == 20
    assert report['unclosed'] == report['unknown_usage'] == report['http_errors'] == 0


@pytest.mark.parametrize('status', [401, 402, 403])
def test_auth_error_stops_dispatch_and_is_accounted(tmp_path, status):
    transport = AccountedTransport(tmp_path / 'agent', tmp_path, 'https://invalid', 'not-real', 'agent', 20, 'task', 'arm')
    transport.original_request = lambda *args, **kwargs: response(status, {'error': {'type': 'authentication_error'}})
    transport.call({'model': 'test'})
    assert (tmp_path / 'dispatch-stop.json').exists()
    with pytest.raises(ModelBudgetExceeded): transport.call({'model': 'test'})
    assert audit(tmp_path)['http_errors'] == 1


def test_exception_is_recorded_without_hidden_retry(tmp_path):
    transport = AccountedTransport(tmp_path / 'agent', tmp_path, 'https://invalid', 'not-real', 'agent', 20, 'task', 'arm')
    def fail(*args, **kwargs): raise requests.Timeout('test')
    transport.original_request = fail
    with pytest.raises(requests.Timeout): transport.call({'model': 'test'})
    assert audit(tmp_path)['receipts'] == 1
    assert audit(tmp_path)['unknown_usage'] == 1


def test_sse_usage_preserved():
    value = response()
    value._content = ('data: ' + json.dumps({'model': 'm', 'choices': [{'delta': {'content': '{}'}}]}) + '\n\n' +
                      'data: ' + json.dumps({'choices': [], 'usage': {'prompt_tokens': 7, 'completion_tokens': 2}}) +
                      '\n\ndata: [DONE]\n').encode()
    assert completion_body(value)['usage']['prompt_tokens'] == 7
    assert value.json()['choices'][0]['message']['content'] == '{}'


def test_no_retry_of_valid_incorrect_results():
    valid = {'record': {'error_class': 'agent_failure'}}
    infra = {'record': {'error_class': 'infra_failure'}}
    records = {('control52', 't'): valid, ('current', 't'): infra}
    assert pending_arms('t', records, {('current', 't'): 1}, 1) == ['current']
    assert pending_arms('t', records, {('current', 't'): 2}, 1) == []


def test_named_extra_infra_retry_is_finite_and_cannot_retry_valid_wrong_results():
    records = {('control52', 't'): {'record': {'error_class': 'agent_failure'}},
               ('current', 't'): {'record': {'error_class': 'infra_failure'}}}
    extras = {'control52/t': 1, 'current/t': 1}
    assert pending_arms('t', records, {('control52', 't'): 2, ('current', 't'): 2}, 1, extras) == ['current']
    assert pending_arms('t', records, {('current', 't'): 3}, 1, extras) == []
    with pytest.raises(ValueError, match='Only one'):
        pending_arms('t', records, {}, 1, {'current/t': 2})


def test_service_reloads_config_even_with_stale_inherited_key(tmp_path, monkeypatch):
    monkeypatch.setenv('BIRD_API_KEY', 'stale-not-real')
    monkeypatch.setenv('BIRD_API_BASE', 'https://stale.invalid/v1')
    called = []
    def load(*args):
        called.append(True)
        monkeypatch.setenv('BIRD_API_BASE', 'https://new.invalid/v1')
    monkeypatch.setattr(coordinator.runpy, 'run_path', load)
    monkeypatch.setattr(coordinator, 'healthy', lambda port: True)
    class Health:
        def json(self): return {'worker': 1, 'run_root': coordinator.linux(tmp_path), 'gateway_host': 'new.invalid'}
    monkeypatch.setattr(coordinator.requests, 'get', lambda *args, **kwargs: Health())
    assert coordinator.start_service(tmp_path, 1, 6600) is None
    assert called == [True]


def test_service_http_wait_covers_two_simulator_calls(monkeypatch):
    from extraction.bird_interact.services import BirdServiceClient, BirdServiceUrls
    client = make_client(BirdServiceClient, BirdServiceUrls(database='db', user_simulator='user'))
    calls = []
    monkeypatch.setattr(client, '_post', lambda *args, **kwargs: calls.append((args, kwargs)) or {'answer': 'ok'})
    assert client.ask_user('task', 'question') == 'ok'
    client.submit('task', 'select 1')
    assert calls[0][1]['timeout'] == 1260
    assert calls[1][1]['timeout'] == 420


def test_simulator_failure_blocks_next_agent_call(tmp_path):
    require_simulator_healthy(tmp_path)
    folder = tmp_path / 'simulator'
    append(folder / 'starts.jsonl', {'attempt_id': 'failed'})
    with pytest.raises(RuntimeError, match='simulator transport failed'):
        require_simulator_healthy(tmp_path)
    append(folder / 'receipts.jsonl', {'attempt_id': 'failed', 'http_status': 503, 'usage_known': False})
    with pytest.raises(RuntimeError, match='simulator transport failed'):
        require_simulator_healthy(tmp_path)
