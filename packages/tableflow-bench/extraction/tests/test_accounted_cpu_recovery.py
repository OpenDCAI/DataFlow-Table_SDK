"""Exercise the real journal, budget and opt-in retry with a fake provider."""

import importlib.util
import json
from pathlib import Path
import sys
from unittest.mock import patch

import pytest
import requests

ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT / 'experiments/spider33'))
sys.path.insert(0, str(ROOT / 'packages/tableflow-bench/extraction/scripts'))
from accounted_cpu_recovery import install, recovered_cpu_attempt_ids, transport_failures
from cpu_overload_recovery_policy import is_cpu_overload
from run_spider2_module_trial import install_budget


def response(status=200, *, cpu=False, usage=True):
    result = requests.Response()
    result.status_code = status
    body = {'choices': [{'message': {'content': '{}'}}]}
    if usage:
        body['usage'] = {'prompt_tokens': 10, 'completion_tokens': 2}
    if cpu:
        body = {'error': {'type': 'new_api_error', 'code': 'system_cpu_overloaded'}}
    elif status != 200:
        body = {'error': {'type': 'other_error', 'code': 'invalid_token'}}
    result._content = json.dumps(body).encode()
    return result


def setup_chain(monkeypatch, tmp_path, responses, *, used=0, recover=True, sleep=None):
    monkeypatch.setenv('BIRD_API_BASE', 'http://offline.invalid/v1')
    monkeypatch.setenv('BIRD_API_KEY', 'offline-not-a-real-key')
    monkeypatch.setenv('EXTRACTION_DEV_CAPTURE_REQUESTS', '1')
    original = requests.sessions.Session.request
    monkeypatch.setattr(requests.sessions.Session, 'request', original)
    calls = []

    def provider(session, method, url, *args, **kwargs):
        calls.append(kwargs.get('json'))
        item = responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr(requests.sessions.Session, 'request', provider)
    spec = importlib.util.spec_from_file_location('cpu_test_journal',
        ROOT / 'packages/tableflow-bench/extraction/scripts/run_extraction_baseline.py')
    journal = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(journal)
    with patch('tableflow.core.openai_anthropic_proxy.ensure_local_proxy_running'):
        # Import-time local configuration must not replace this fake endpoint.
        monkeypatch.setenv('BIRD_API_BASE', 'http://offline.invalid/v1')
        monkeypatch.setenv('BIRD_API_KEY', 'offline-not-a-real-key')
        journal.initialize('offline', str(tmp_path), stop_on_transport_error=True,
            defer_transport_stop_for=is_cpu_overload if recover else None)
    generator = type('Generator', (), {'runtime_metadata': {}})()
    budget = install_budget(20, generator, tmp_path)
    budget['used'] = used
    delays = []
    if recover:
        install(budget, tmp_path, sleep=sleep or delays.append)
    return budget, calls, delays


def receipts(tmp_path, folder):
    return [json.loads(line) for file in (tmp_path / folder).glob('*.jsonl')
            for line in file.read_text(encoding='utf-8').splitlines()]


def test_busy_then_success_counts_both_calls_and_preserves_unknown_cost(monkeypatch, tmp_path):
    budget, calls, delays = setup_chain(monkeypatch, tmp_path, [response(503, cpu=True), response()])
    result = requests.post('http://offline.invalid/v1/chat/completions', json={'model': 'offline', 'messages': []})
    starts, ends = receipts(tmp_path, 'attempt-starts'), receipts(tmp_path, 'usage-ledger')
    assert result.status_code == 200, (result.text, ends, delays)
    assert budget['used'] == 2 and delays == [30]
    assert calls[0] == calls[1]
    assert len(starts) == len(ends) == 2
    assert {x['attempt_id'] for x in starts} == {x['attempt_id'] for x in ends}
    assert not ends[0]['usage_known'] and ends[0]['transport_recovery_deferred']
    assert ends[0]['error_code'] == 'system_cpu_overloaded'
    assert not (tmp_path / 'stop-requested').exists()
    assert recovered_cpu_attempt_ids(tmp_path) == {ends[0]['attempt_id']}
    assert starts[0]['request_snapshot']['sha256'] == starts[1]['request_snapshot']['sha256']
    assert transport_failures(ends, tmp_path, final=True) == []
    assert len(ends) == 2 and sum(not r['usage_known'] for r in ends) == 1


def test_strict_default_still_stops_after_first_busy_response(monkeypatch, tmp_path):
    budget, calls, _ = setup_chain(monkeypatch, tmp_path, [response(503, cpu=True)], recover=False)
    result = requests.post('http://offline.invalid/v1/chat/completions', json={'model': 'offline'})
    assert result.status_code == 503 and budget['used'] == 1 and len(calls) == 1
    assert (tmp_path / 'stop-requested').exists()
    assert not receipts(tmp_path, 'usage-ledger')[0].get('transport_recovery_deferred')


@pytest.mark.parametrize('failure', [response(401), response(503), response(200, usage=False), requests.ConnectionError('reset')])
def test_other_failures_never_retry(monkeypatch, tmp_path, failure):
    budget, calls, delays = setup_chain(monkeypatch, tmp_path, [failure])
    if isinstance(failure, Exception):
        with pytest.raises(requests.ConnectionError):
            requests.post('http://offline.invalid/v1/chat/completions', json={'model': 'offline'})
    else:
        requests.post('http://offline.invalid/v1/chat/completions', json={'model': 'offline'})
    assert budget['used'] == 1 and len(calls) == 1 and delays == []
    assert (tmp_path / 'stop-requested').exists()
    assert not recovered_cpu_attempt_ids(tmp_path)


def test_repeated_busy_stops_at_three_accounted_attempts(monkeypatch, tmp_path):
    budget, calls, delays = setup_chain(monkeypatch, tmp_path, [response(503, cpu=True) for _ in range(3)])
    result = requests.post('http://offline.invalid/v1/chat/completions', json={'model': 'offline'})
    assert result.status_code == 503 and budget['used'] == 3 and len(calls) == 3 and delays == [30, 60]
    assert (tmp_path / 'stop-requested').exists()
    assert len(receipts(tmp_path, 'usage-ledger')) == 3 and not recovered_cpu_attempt_ids(tmp_path)


def test_last_budget_slot_cannot_dispatch_a_twenty_first_request(monkeypatch, tmp_path):
    budget, calls, delays = setup_chain(monkeypatch, tmp_path, [response(503, cpu=True)], used=19)
    requests.post('http://offline.invalid/v1/chat/completions', json={'model': 'offline'})
    assert budget['used'] == 20 and len(calls) == 1 and delays == []
    assert (tmp_path / 'stop-requested').exists()


def test_exhausted_budget_preserves_original_local_error_without_provider_call(monkeypatch, tmp_path):
    budget, calls, delays = setup_chain(monkeypatch, tmp_path, [], used=20)
    result = requests.post('http://offline.invalid/v1/chat/completions', json={'model': 'offline'})
    assert result.status_code == 400
    assert result.json()['error']['type'] == 'local_model_step_budget_exhausted'
    assert budget['used'] == 20 and calls == [] and delays == []
    assert not receipts(tmp_path, 'attempt-starts')


def test_external_stop_during_backoff_prevents_another_dispatch(monkeypatch, tmp_path):
    def external_sleep(seconds):
        (tmp_path / 'stop-requested').write_text('{"reason":"external_stop"}', encoding='utf-8')

    budget, calls, _ = setup_chain(monkeypatch, tmp_path, [response(503, cpu=True)], sleep=external_sleep)
    result = requests.post('http://offline.invalid/v1/chat/completions', json={'model': 'offline'})
    assert result.status_code == 503 and budget['used'] == 1 and len(calls) == 1
    assert len(receipts(tmp_path, 'usage-ledger')) == 1
    assert not recovered_cpu_attempt_ids(tmp_path)
    assert json.loads((tmp_path / 'stop-requested').read_text(encoding='utf-8'))['reason'] == 'external_stop'


def test_deferred_but_unrecovered_error_is_invalid_at_completion(monkeypatch, tmp_path):
    setup_chain(monkeypatch, tmp_path, [response(503, cpu=True) for _ in range(3)])
    requests.post('http://offline.invalid/v1/chat/completions', json={'model': 'offline'})
    ends = receipts(tmp_path, 'usage-ledger')
    assert transport_failures(ends, tmp_path) == []
    assert len(transport_failures(ends, tmp_path, final=True)) == 3


def test_false_recovery_claim_cannot_hide_payload_changes(monkeypatch, tmp_path):
    setup_chain(monkeypatch, tmp_path, [response(503, cpu=True), response()])
    requests.post('http://offline.invalid/v1/chat/completions', json={'model': 'offline'})
    ends = receipts(tmp_path, 'usage-ledger')
    ends[-1]['request_snapshot']['sha256'] = 'different'
    with pytest.raises(ValueError, match='actual upstream JSON payload'):
        transport_failures(ends, tmp_path, final=True)
