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


def test_truncated_capture_is_unknown_not_a_false_protocol_success_or_failure():
    shape = probe.response_shape(receipt(), {'saved_text_truncated': True,
                                            'redacted_wire_text': 'PRIVATE_PARTIAL_CAPTURE'})
    assert shape['full_body_json_complete'] is None and not shape['capture_complete']
    assert shape['upstream_error_codes'] is None
    assert 'PRIVATE_PARTIAL_CAPTURE' not in str(shape)


def test_http_200_error_frame_is_not_misreported_as_a_model_json_mistake():
    wire = 'data: ' + json.dumps({'error': {'code': 'get_channel_failed', 'message': 'PRIVATE_DETAIL'}}) + '\n'
    wire += 'data: ' + json.dumps({'choices': [], 'usage': {'prompt_tokens': 5, 'completion_tokens': 0}}) + '\n'
    wire += 'data: [DONE]\n'
    shape = probe.response_shape(receipt(), {'redacted_wire_text': wire, 'choices': []})
    assert shape['upstream_error_codes'] == ['get_channel_failed']
    assert shape['content_characters'] == 0 and 'PRIVATE_DETAIL' not in str(shape)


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


def test_shared_revision_stages_only_the_four_reviewed_product_files(tmp_path):
    import hashlib
    import subprocess
    commit = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=probe.formal.ROOT, text=True).strip()
    staged, actual = probe.stage_shared_revision(commit, tmp_path / 'candidate')
    assert actual == commit
    paths = {path.relative_to(staged) for path in staged.rglob('*.py')}
    assert paths == set(probe.SHARED_PRODUCT_FILES)
    for path in probe.SHARED_PRODUCT_FILES:
        original = subprocess.check_output(['git', 'show', commit + ':src/' + path.as_posix()], cwd=probe.formal.ROOT)
        assert probe.formal.digest(staged / path) == hashlib.sha256(original).hexdigest()


def test_shared_revision_will_not_overwrite_an_existing_snapshot(tmp_path):
    with pytest.raises(ValueError, match='fresh candidate'):
        probe.stage_shared_revision('HEAD', tmp_path)


def test_port_selection_can_leave_an_unavailable_old_diagnostic_block(monkeypatch):
    seen = []
    def available(ports):
        seen.append(ports)
        return ports == [20000, 20001]
    monkeypatch.setattr(probe.auto, 'ports_available', available)
    assert probe.select_probe_ports() == [20000]
    assert seen[0] == [47000, 47001] and seen[-1] == [20000, 20001]


def test_no_port_pair_prevents_preparation_instead_of_choosing_an_occupied_port(monkeypatch):
    monkeypatch.setattr(probe.auto, 'ports_available', lambda ports: False)
    assert probe.select_probe_ports() is None


def test_eof_policy_cannot_be_smuggled_into_a_historical_patch(tmp_path):
    with pytest.raises(ValueError, match='explicit shared product revision'):
        probe.prepare(tmp_path / 'new', tmp_path / 'formal', 'generic', allow_eof_object_closure=True)
    assert not (tmp_path / 'new').exists()


def test_length_retry_allowance_is_explicit_and_does_not_enable_eof_salvage():
    assert probe.explicit_protocol_options('frozen-shared', False, 4000) == {
        'format_retry_max_output_tokens': 4000}
    assert probe.explicit_protocol_options('frozen-shared', False, None) == {}


@pytest.mark.parametrize('limit', [True, 0, -1, 4000.0, '4000'])
def test_invalid_retry_allowance_is_rejected(limit):
    with pytest.raises(ValueError, match='positive integer'):
        probe.explicit_protocol_options('frozen-shared', False, limit)


def test_retry_allowance_cannot_be_added_to_historical_patch():
    with pytest.raises(ValueError, match='explicit shared product revision'):
        probe.explicit_protocol_options(None, False, 4000)


def test_probe_model_budget_keeps_campaign_origin_not_new_diagnostic_balance(monkeypatch):
    plan = {'model': 'generic', 'opening_quota': {'total_used': 1000},
            'campaign_opening_quota': {'total_used': 100}, 'model_cycle_stop_usd': 350,
            'reserve_usd': 20, 'model_budget_evidence': {'path': 'frozen', 'sha256': 'hash'}}
    seen = []
    monkeypatch.setattr(probe, 'observed_plan_spend', lambda budget, current: seen.append(budget) or 7)
    assert probe.campaign_spend(plan, {'total_used': 1100}) == 7
    assert seen == [{'model': 'generic', 'opening_quota': {'total_used': 100},
                     'observed_stop_usd': 350, 'reserve_usd': 20,
                     'model_budget_evidence': {'path': 'frozen', 'sha256': 'hash'}}]


def test_frozen_health_profile_refuses_implicit_candidate_change(tmp_path):
    with pytest.raises(ValueError, match='cannot alter'):
        probe.prepare(tmp_path / 'fresh', tmp_path / 'formal', 'generic',
                      frozen_only=True, candidate_revision='some-commit')
    assert not (tmp_path / 'fresh').exists()


def test_recorded_profile_health_check_refuses_implicit_candidate_change(tmp_path):
    with pytest.raises(ValueError, match='cannot alter'):
        probe.prepare(tmp_path / 'fresh', tmp_path / 'formal', 'generic',
                      recorded_profile_only=True, candidate_revision='some-commit')
    assert not (tmp_path / 'fresh').exists()


def test_recorded_profile_requires_closed_controller_and_no_live_owner(tmp_path, monkeypatch):
    import resume_bird_formal as recovery
    values = {'progress.json': {'state': 'controllers_closed'},
              'coordinator_pid.json': {'pid': 11, 'children': {'bird': 12}}}
    monkeypatch.setattr(probe.formal, 'read', lambda path: values[path.name])
    monkeypatch.setattr(recovery, 'process_alive', lambda pid: False)
    state = {'state': 'completed', 'workers': [{'pid': None}]}
    assert probe.origin_ready(tmp_path, state, True)
    assert not probe.origin_ready(tmp_path, state, False)
    monkeypatch.setattr(recovery, 'process_alive', lambda pid: pid == 12)
    assert not probe.origin_ready(tmp_path, state, True)
    assert not probe.origin_ready(tmp_path, {'state': 'running', 'workers': []}, True)


def test_child_window_keeps_complete_quota_but_does_not_replace_parent_cycle():
    quota = {'total_available': 100000000, 'total_used': 300000000, 'total_granted': 400000000}
    budget = probe.diagnostic_window_budget(quota)
    assert budget['observed_stop_usd'] == 3
    assert all(budget['opening_quota'][key] == value for key, value in quota.items())
    assert budget['opening_quota']['available_units'] == 100000000
    assert budget['opening_quota']['available_usd'] == 200
    assert 'campaign_opening_quota' not in budget and 'model_budget_evidence' not in budget
