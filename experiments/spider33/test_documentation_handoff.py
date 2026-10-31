from copy import deepcopy
import json
from types import SimpleNamespace

import pytest
import requests

import probe_documentation_handoff as probe


def payload(blocks):
    return {'model': 'offline', 'max_tokens': 8192, 'messages': [
        {'role': 'system', 'content': 'Same policy.'},
        {'role': 'user', 'content': 'Same question.\nSchema context JSON:\n' + json.dumps({
            'tables': [], 'semantic_context': json.dumps({'public_model_contract': {'name': 'a'},
                'referenced_documentation': {'blocks': blocks}})}) + '\nSame planning evidence.'}]}


def test_pair_changes_only_retrieved_documentation():
    left, right = payload([]), payload([{'name': 'metric'}])
    probe.validate_pair(left, right)
    changed = deepcopy(right)
    changed['max_tokens'] = 1
    with pytest.raises(ValueError):
        probe.validate_pair(left, changed)
    changed = deepcopy(right)
    changed['messages'][1]['content'] += ' Extra instruction.'
    with pytest.raises(ValueError):
        probe.validate_pair(left, changed)


@pytest.mark.parametrize('failure', [None, 'transport', 'http', 'unknown_usage'])
def test_two_actual_dispatches_maximum_no_retry_and_terminal_failure_stops(tmp_path, monkeypatch, failure):
    monkeypatch.setattr(probe, 'OUTPUT', tmp_path)
    probe.helper.save(tmp_path / 'manifest.json', {'arms': list(probe.ARMS), 'maximum_model_calls': 2,
        'automatic_retries': False, 'observed_spend_stop_usd': 1, 'frozen_sha256': {},
        'runtime_sha256': {}, 'kind': 'fixture'})
    for arm in probe.ARMS:
        probe.helper.save(tmp_path / (arm + '.json'), payload([] if arm == probe.ARMS[0] else [{'name': 'metric'}]))
    monkeypatch.setattr(probe.runpy, 'run_path', lambda *_: None)
    monkeypatch.setenv('BIRD_API_BASE', 'http://39.96.222.203:3000/v1')
    monkeypatch.setenv('BIRD_API_KEY', 'fixture-not-a-secret')
    journal = SimpleNamespace(capture_request_payload=lambda *_: {},
                              append_json=lambda *_: None)
    quota = SimpleNamespace(quota_snapshot=lambda *_: {'total_available': 100000000, 'total_granted': 150000000})
    monkeypatch.setattr(probe.helper, 'load', lambda name, _: journal if name == 'docs_journal' else quota)
    monkeypatch.setattr(probe.time, 'sleep', lambda *_: None)
    monkeypatch.setattr(probe, 'observe', lambda *_: {'rows': 1})
    calls = []

    def dispatch(self, *args, **kwargs):
        calls.append(kwargs)
        if failure == 'transport':
            raise requests.ReadTimeout('Fixture')
        response = requests.Response()
        response.status_code = 403 if failure == 'http' else 200
        response._content = json.dumps({'usage': None if failure == 'unknown_usage' else {'prompt_tokens': 1}}).encode()
        return response

    monkeypatch.setattr(requests.Session, 'post', dispatch)
    probe.run()
    assert len(calls) == (2 if failure is None else 1)
    assert all(call['allow_redirects'] is False for call in calls)
    closed = probe.helper.read(tmp_path / 'closed.json')
    assert closed['requests_completed'] == len(calls) and closed['automatic_restart'] is False
    with pytest.raises(ValueError, match='Used diagnostic'):
        probe.run()
