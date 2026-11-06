"""Diagnostic publication preserves response evidence without publishing SQL."""

import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[4] / 'experiments'))
import run_bird_protocol_probe as probe


def receipt():
    return {'request_number': 1, 'time_utc': '2026-11-07T00:00:00+08:00',
            'max_tokens': 4000, 'reported_model': 'test', 'usage': {'completion_tokens': 125},
            'response_snapshot_sha256': 'sha'}


def test_stop_finish_is_not_mistaken_for_complete_json():
    text = '{"action":"submit_sql","arguments":{"sql":"PRIVATE_SQL'
    wire = 'data: ' + json.dumps({'id': 'opaque-id', 'choices': [{'delta': {'content': text}}]}) + '\n\ndata: [DONE]\n'
    shape = probe.response_shape(receipt(), {'redacted_wire_text': wire,
                                            'choices': [{'finish_reason': 'stop'}]})
    assert shape['finish_reason'] == 'stop' and not shape['full_body_json_complete']
    assert shape['submit_action_prefix_present'] and shape['completion_ids'] == ['opaque-id']
    assert shape['completion_tokens'] == 125 and 'PRIVATE_SQL' not in str(shape)


def test_complete_nonstreamed_reply_is_reported_without_contents():
    text = json.dumps({'action': 'submit_sql', 'arguments': {'sql': 'PRIVATE_SQL'}})
    body = {'id': 'opaque-id', 'choices': [{'message': {'content': text}}]}
    shape = probe.response_shape(receipt(), {'redacted_wire_text': json.dumps(body),
                                            'choices': [{'finish_reason': 'stop'}]})
    assert shape['full_body_json_complete'] and shape['submit_action_prefix_present']
    assert 'PRIVATE_SQL' not in str(shape)


def test_prepare_requires_bird_to_be_held_before_any_credential_or_quota_call(tmp_path, monkeypatch):
    data = {'manifest.json': {'model': 'deepseek-v4-flash'},
            'runtime.json': {'task_ids': ['alien_5']},
            'progress.json': {'state': 'running', 'workers': [{'pid': 123}]}}
    monkeypatch.setattr(probe.formal, 'read', lambda path: data[path.name])
    monkeypatch.setattr(probe.formal.common, 'credentials',
                        lambda: pytest.fail('No credentials should be loaded before the stop gate.'))
    with pytest.raises(ValueError, match='held and drained'):
        probe.prepare(tmp_path / 'new', tmp_path / 'formal', 'alien_5')
    assert not (tmp_path / 'new').exists()
