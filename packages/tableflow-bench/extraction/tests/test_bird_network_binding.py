import json
from pathlib import Path
import sys

import pytest
import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[4] / 'experiments/bird_interact'))
import runtime_common as runtime


def test_opt_in_device_binding_preserves_payload_and_one_request(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime.sys, 'platform', 'linux')
    monkeypatch.setattr(runtime.socket, 'SO_BINDTODEVICE', 25, raising=False)
    monkeypatch.setattr(runtime.socket, 'if_nametoindex', lambda name: 3)
    transport = runtime.AccountedTransport(tmp_path / 'simulator', tmp_path, 'http://invalid', 'not-real',
        'simulator', 100, 'task', 'current', network_device='eth3')
    calls = []
    def original(session, method, url, **kwargs):
        adapter = session.get_adapter(url)
        options = adapter.poolmanager.connection_pool_kw['socket_options']
        assert (runtime.socket.SOL_SOCKET, 25, b'eth3\0') in options
        assert adapter.max_retries.total == 0
        calls.append(kwargs['json'])
        response = requests.Response()
        response.status_code = 200
        response._content = json.dumps({'choices': [], 'usage': {'prompt_tokens': 10, 'completion_tokens': 2}}).encode()
        return response
    transport.original_request = original
    body = {'model': 'same', 'messages': [{'role': 'user', 'content': 'same official prompt'}], 'max_tokens': 500, 'stream': False}
    transport.call(body)
    assert calls == [body]
    assert runtime.audit(tmp_path)['starts'] == runtime.audit(tmp_path)['receipts'] == 1
    assert runtime.events(tmp_path / 'simulator/receipts.jsonl')[0]['network_device'] == 'eth3'


def test_device_is_explicit_and_never_silently_falls_back(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime.sys, 'platform', 'linux')
    with pytest.raises(ValueError):
        runtime.AccountedTransport(tmp_path, tmp_path, 'http://invalid', 'not-real', 'simulator', 1, 't', 'a', network_device='bad/interface')
    def absent(name): raise OSError('No such device')
    monkeypatch.setattr(runtime.socket, 'if_nametoindex', absent)
    with pytest.raises(OSError, match='No such device'):
        runtime.AccountedTransport(tmp_path, tmp_path, 'http://invalid', 'not-real', 'simulator', 1, 't', 'a', network_device='eth3')
