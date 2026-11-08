"""Offline replay must distinguish answer content from capture format and reasoning."""

import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[4] / 'experiments'))
from audit_extraction_anomalies import canonical, completion_text, failure_kind


def test_json_snapshot_does_not_become_a_false_empty_reply():
    wire = json.dumps({'choices': [{'message': {'content': '{"action":"get_schema"}'},
                                  'finish_reason': 'stop'}]})
    assert completion_text({'redacted_wire_text': wire}) == ('{"action":"get_schema"}', 'stop', 'json')


def test_sse_collects_only_visible_choice_zero_not_reasoning():
    frames = [
        {'choices': [{'index': 0, 'delta': {'reasoning_content': 'PRIVATE_REASONING'}}]},
        {'choices': [{'index': 1, 'delta': {'content': 'OTHER_CHOICE'}}]},
        {'choices': [{'index': 0, 'delta': {'content': '{"action":'}}]},
        {'choices': [{'index': 0, 'delta': {'content': '"get_schema"}'}, 'finish_reason': 'stop'}]},
    ]
    wire = '\n'.join('data: ' + json.dumps(frame) for frame in frames) + '\ndata: [DONE]\n'
    assert completion_text({'redacted_wire_text': wire}) == ('{"action":"get_schema"}', 'stop', 'sse')


def test_sse_without_answer_choice_is_explicit_error():
    with pytest.raises(ValueError, match='No visible completion choice'):
        completion_text({'redacted_wire_text': 'data: {"usage":{"total_tokens":10}}\ndata: [DONE]'})


def test_nontext_content_is_not_stringified_into_fake_model_output():
    wire = json.dumps({'choices': [{'message': {'content': [{'text': 'x'}]}}]})
    with pytest.raises(ValueError, match='Non-text'):
        completion_text({'redacted_wire_text': wire})


def test_historical_selection_retains_wrong_not_best_scoring_record():
    rows = [{'task_id': 'x', 'error_class': None, 'score': 1},
            {'task_id': 'x', 'error_class': 'infra_failure'},
            {'task_id': 'x', 'error_class': 'agent_failure', 'score': 0}]
    assert canonical(rows)['x']['score'] == 0


def test_no_workspace_edit_is_not_a_timeout_or_a_score():
    row = {'error_class': 'agent_failure',
           'error': 'Agent exited without changing any public project file; cannot submit.'}
    assert failure_kind(row) == 'no_workspace_edits'
    assert failure_kind({'error_class': None}) == 'no_agent_exception'
