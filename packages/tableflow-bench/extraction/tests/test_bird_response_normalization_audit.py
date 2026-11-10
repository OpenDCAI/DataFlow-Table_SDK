"""Offline stream replay must neither invent delimiters nor leak SQL content."""

import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT / 'experiments'))
sys.path.insert(0, str(ROOT / 'experiments/bird_interact'))
import audit_bird_response_normalization as audit
import runtime_common as runtime


def snapshot(content):
    wire = 'data: ' + json.dumps({'choices': [{'delta': {'content': content}}]}) + '\n\n'
    wire += 'data: ' + json.dumps({'choices': [{'delta': {}, 'finish_reason': 'stop'}]}) + '\n\n'
    wire += 'data: [DONE]\n'
    return {'http_status': 200, 'saved_text_truncated': False, 'redacted_wire_text': wire}


def test_malformed_saved_response_is_preserved_not_completed_or_published():
    result = audit.replay(snapshot('{"action":"submit_sql","sql":"PRIVATE_SQL'), runtime)
    assert result['normalization_preserved_content']
    assert not result['raw_assistant_body_is_complete_json']
    assert result['done_marker_present'] and result['finish_reason'] == 'stop'
    assert 'PRIVATE_SQL' not in str(result)


def test_closing_delimiters_in_a_late_fragment_are_retained():
    value = snapshot('{"sql":"PRIVATE_SQL')
    final = 'data: ' + json.dumps({'choices': [{'delta': {'content': '"}'}}]}) + '\n\n'
    value['redacted_wire_text'] = value['redacted_wire_text'].replace('data: [DONE]', final + 'data: [DONE]')
    result = audit.replay(value, runtime)
    assert result['normalization_preserved_content'] and result['raw_assistant_body_is_complete_json']
    assert 'PRIVATE_SQL' not in str(result)


def test_content_loss_is_observable_not_misreported_as_an_upstream_failure():
    wrong = SimpleNamespace(buffer_sse_until_done=runtime.buffer_sse_until_done,
                            completion_body=lambda response: {'choices': [{'message': {'content': 'lost'}}]})
    result = audit.replay(snapshot('{"ok":true}'), wrong)
    assert not result['normalization_preserved_content']


def test_partial_saved_wire_cannot_prove_local_losslessness():
    value = snapshot('{}')
    value['saved_text_truncated'] = True
    with pytest.raises(ValueError, match='truncated'):
        audit.replay(value, runtime)
