"""Resume without score selection, and preserve usage after SSE error frames."""

import importlib.util
import json
from pathlib import Path
import sys

import pytest
import requests

ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT / 'experiments/bird_interact'))
import runtime_common
import run_comparison
sys.path.insert(0, str(ROOT / 'experiments'))
import resume_bird_formal


def response(frames):
    result = requests.Response()
    result.status_code = 200
    result.headers['content-type'] = 'text/event-stream'
    result._content = ''.join('data: ' + json.dumps(frame) + '\n\n' for frame in frames).encode() + b'data: [DONE]\n\n'
    return result


def test_error_frame_keeps_accounting_tail_without_becoming_success():
    result = response([{'error': {'type': 'bad_response_status_code', 'message': 'upstream error'}},
        {'choices': [], 'usage': {'prompt_tokens': 12692, 'completion_tokens': 0}}])
    body = runtime_common.completion_body(result)
    assert body['error']['type'] == 'bad_response_status_code'
    assert body['usage']['prompt_tokens'] == 12692
    assert not body.get('choices')
    assert result.json() == body


def test_error_without_usage_remains_unknown():
    body = runtime_common.completion_body(response([{'error': {'type': 'upstream_error'}}]))
    assert body.get('error') and 'usage' not in body


def test_content_before_error_does_not_hide_the_error():
    body = runtime_common.completion_body(response([
        {'choices': [{'delta': {'content': 'partial answer'}}]},
        {'error': {'type': 'interrupted'}}, {'usage': {'prompt_tokens': 1, 'completion_tokens': 2}}]))
    assert body['error']['type'] == 'interrupted' and not body.get('choices')
    assert body['usage']['completion_tokens'] == 2


def test_retained_wrong_and_right_are_both_final(tmp_path):
    old = [{'arm': 'current', 'task_id': key, 'record': {'phase1_passed': value}}
           for key, value in [('wrong', False), ('right', True)]]
    for row in old:
        runtime_common.append(tmp_path / 'retained-records.jsonl', row)
    rows = run_comparison.canonical(tmp_path)
    assert len(rows) == 2
    assert not run_comparison.pending_arms('wrong', rows, {}, 1, arms=('current',))
    assert not run_comparison.pending_arms('right', rows, {}, 1, arms=('current',))


def test_retained_task_cannot_be_dispatched_again(tmp_path):
    row = {'arm': 'current', 'task_id': 'a', 'record': {'phase1_passed': False}}
    runtime_common.append(tmp_path / 'retained-records.jsonl', row)
    runtime_common.append(tmp_path / 'records.jsonl', {**row, 'record': {'phase1_passed': True}})
    with pytest.raises(ValueError, match='incorrectly dispatched'):
        run_comparison.canonical(tmp_path)


def test_infra_records_cannot_be_mislabeled_as_retained_valid(tmp_path):
    runtime_common.append(tmp_path / 'retained-records.jsonl', {
        'arm': 'current', 'task_id': 'a', 'record': {'error_class': 'infra_failure'}})
    with pytest.raises(ValueError, match='Only valid'):
        run_comparison.canonical(tmp_path)


def bird_stopped_with_live_sibling(root):
    runtime_common.write(root / 'progress.json', {'state': 'running', 'children': {
        'bird': {'pid': 123, 'running': False, 'exit_code': 0},
        'spider': {'pid': 456, 'running': True, 'exit_code': None}}})
    runtime_common.write(root / 'bird/progress.json', {'state': 'stopped', 'workers': []})


def test_live_spider_recovery_requires_explicit_branch_permission(tmp_path):
    bird_stopped_with_live_sibling(tmp_path)
    with pytest.raises(ValueError, match='confirmed closed'):
        resume_bird_formal.require_bird_closed(tmp_path)


def test_sibling_does_not_need_restart_when_bird_is_verified_dead(tmp_path, monkeypatch):
    bird_stopped_with_live_sibling(tmp_path)
    monkeypatch.setattr(resume_bird_formal, 'process_alive', lambda pid: False)
    resume_bird_formal.require_bird_closed(tmp_path, allow_live_spider=True)


def test_journal_alone_cannot_authorize_duplicate_live_bird(tmp_path, monkeypatch):
    bird_stopped_with_live_sibling(tmp_path)
    monkeypatch.setattr(resume_bird_formal, 'process_alive', lambda pid: True)
    with pytest.raises(ValueError, match='still alive'):
        resume_bird_formal.require_bird_closed(tmp_path, allow_live_spider=True)


def test_admission_lock_prevents_live_sibling_recovery(tmp_path, monkeypatch):
    bird_stopped_with_live_sibling(tmp_path)
    monkeypatch.setattr(resume_bird_formal, 'process_alive', lambda pid: False)
    (tmp_path / 'bird/coordinator.lock').write_text('123')
    with pytest.raises(ValueError, match='lock'):
        resume_bird_formal.require_bird_closed(tmp_path, allow_live_spider=True)


def test_preserved_attempt_numbers_allow_only_one_total_infra_retry(tmp_path, monkeypatch):
    rows = [{'task_id': 'a', 'arm': 'current', 'attempt': n,
             'record': {'error_class': 'infra_failure'}} for n in (1, 2)]
    for row in rows:
        runtime_common.append(tmp_path / 'bird/records.jsonl', row)
    monkeypatch.setattr(resume_bird_formal.auditor, 'linked_roots', lambda root: [root])
    prior = resume_bird_formal.prior_infra_attempts(tmp_path, {'a'})
    assert prior['a']['attempt'] == 2
    assert not run_comparison.pending_arms('a', {('current', 'a'): prior['a']},
        {('current', 'a'): 2}, 1, arms=('current',))
