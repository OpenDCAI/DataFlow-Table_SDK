"""Request evidence is opt-in, durable before dispatch and credential-redacted."""

import hashlib
import importlib.util
import json
import os
from pathlib import Path
from unittest.mock import Mock, patch
import uuid

import pytest
import requests


ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location('snapshot_journal', ROOT /
    'packages/tableflow-bench/extraction/scripts/run_extraction_baseline.py')
journal = importlib.util.module_from_spec(spec)
spec.loader.exec_module(journal)


def test_body_capture_redacts_without_mutating_payload_and_never_overwrites(tmp_path):
    payload = {'messages': [{'role': 'user', 'content': 'testing-secret'}], 'model': 'offline'}
    attempt = uuid.uuid4().hex
    with patch.dict(os.environ, {'BIRD_API_KEY': 'testing-secret'}):
        evidence = journal.capture_request_payload(tmp_path, attempt, payload)
        with pytest.raises(FileExistsError):
            journal.capture_request_payload(tmp_path, attempt, payload)
    raw = (tmp_path / evidence['path']).read_bytes()
    assert b'testing-secret' not in raw and b'[REDACTED]' in raw
    assert hashlib.sha256(raw).hexdigest() == evidence['sha256']
    assert evidence['redacted'] and payload['messages'][0]['content'] == 'testing-secret'


@pytest.mark.parametrize('capture', [False, True])
def test_journal_evidence_exists_before_dispatch_only_when_enabled(tmp_path, capture):
    sent = []

    def fake(session, method, url, **kwargs):
        sent.append(kwargs['json'])
        starts = [json.loads(line) for file in (tmp_path / 'attempt-starts').glob('*.jsonl')
                  for line in file.read_text(encoding='utf-8').splitlines()]
        assert len(starts) == 1
        if capture:
            body = tmp_path / starts[0]['request_snapshot']['path']
            assert body.is_file() and json.loads(body.read_text(encoding='utf-8')) == kwargs['json']
        response = requests.Response()
        response.status_code = 200
        response._content = b'{"usage":{},"choices":[]}'
        return response

    with patch('tableflow.core.openai_anthropic_proxy.ensure_local_proxy_running'), \
            patch.dict(os.environ, {'BIRD_API_BASE': 'http://offline.invalid/v1', 'BIRD_API_KEY': 'test-key',
                                'EXTRACTION_DEV_CAPTURE_REQUESTS': '1' if capture else '0'}), \
            patch.object(requests.sessions.Session, 'request', fake):
        journal.initialize('offline', str(tmp_path))
        requests.post('http://offline.invalid/v1/chat/completions', json={'model': 'offline', 'messages': []})
    assert len(sent) == 1
    assert len(list((tmp_path / 'request-snapshots').glob('*.json'))) == int(capture)
    assert len(list((tmp_path / 'usage-ledger').glob('*.jsonl'))) == 1


def test_capture_failure_prevents_upstream_dispatch(tmp_path):
    sent = Mock(side_effect=AssertionError('Must not dispatch'))
    with patch('tableflow.core.openai_anthropic_proxy.ensure_local_proxy_running'), \
            patch.dict(os.environ, {'BIRD_API_BASE': 'http://offline.invalid/v1', 'BIRD_API_KEY': 'test-key',
                                'EXTRACTION_DEV_CAPTURE_REQUESTS': '1'}), \
            patch.object(requests.sessions.Session, 'request', sent), \
            patch.object(journal, 'capture_request_payload', side_effect=OSError('Disk full')):
        journal.initialize('offline', str(tmp_path))
        with pytest.raises(OSError, match='Disk full'):
            requests.post('http://offline.invalid/v1/chat/completions', json={'model': 'offline'})
    sent.assert_not_called()
    assert not (tmp_path / 'attempt-starts').exists()
