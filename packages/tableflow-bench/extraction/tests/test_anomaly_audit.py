"""Offline replay must distinguish answer content from capture format and reasoning."""

import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[4] / 'experiments'))
from audit_extraction_anomalies import archive_inventory, canonical, completion_text, failure_kind
import audit_extraction_anomalies as anomaly
from types import SimpleNamespace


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


def test_archive_inventory_is_scoped_and_does_not_claim_all_history(monkeypatch, tmp_path):
    calls = []
    def checked(command, **kwargs):
        calls.append(command)
        return 'origin/main\n' if 'for-each-ref' in command else 'a' * 40
    def run(command, **kwargs):
        calls.append(command)
        assert command[:4] == ['git', 'ls-tree', '-r', '--name-only']
        assert command[5:] == ['--', anomaly.BASE + 'results', anomaly.BASE + 'evaluation_artifacts', 'docs']
        return SimpleNamespace(returncode=0, stdout=b'docs/overview.md\n')
    monkeypatch.setattr(anomaly.subprocess, 'check_output', checked)
    monkeypatch.setattr(anomaly.subprocess, 'run', run)
    value = archive_inventory(tmp_path)
    assert value['model_calls'] == 0 and value['refs'][0]['state'] == 'tree_verified'
    assert 'does not prove' in value['scope']
    assert not any('rev-list' in c or '--all' in c for c in calls)


def test_archive_inventory_refuses_unreviewed_unbounded_remote_tip_search(monkeypatch, tmp_path):
    monkeypatch.setattr(anomaly.subprocess, 'check_output',
                        lambda *a, **k: '\n'.join('origin/' + str(i) for i in range(33)))
    with pytest.raises(ValueError, match='explicit remote-tip scope'):
        archive_inventory(tmp_path)
