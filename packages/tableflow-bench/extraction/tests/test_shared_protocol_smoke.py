"""The small live-check command is tested against an entirely local fake HTTP transport."""

import importlib
import json
import os
from pathlib import Path
import sys

import pytest
import requests


ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT / 'experiments'))
import check_shared_completion_protocol as smoke


@pytest.fixture
def local_transport(monkeypatch):
    proxy = importlib.import_module('tableflow.core.openai_anthropic_proxy')
    monkeypatch.setattr(os, 'environ', {**os.environ, 'BIRD_API_KEY': 'offline-dummy',
        'BIRD_API_BASE': 'http://offline.invalid/v1'})
    monkeypatch.setattr(smoke.formal.common, 'credentials', lambda: None)
    monkeypatch.setattr(smoke.formal, 'query_quota', lambda: {
        'total_available': 100000000, 'total_granted': 400000000, 'total_used': 300000000})
    monkeypatch.setattr(proxy, 'ensure_local_proxy_running', lambda: None)
    # Track restoration of the two globals intentionally wrapped by initialize/run.
    monkeypatch.setattr(requests, 'post', requests.post)
    calls, behavior = [], {'malformed': False, 'unknown': False}
    def http(session, method, url, *args, **kwargs):
        assert method.upper() == 'POST' and url == 'http://offline.invalid/v1/chat/completions'
        payload = kwargs['json']
        assert payload['stream'] is True
        calls.append(payload)
        if behavior['malformed']:
            content = '{'
        elif 'ExternalRepairPlan' in str(payload['messages']):
            content = json.dumps({'changed_assumption': 'Use the public column id.',
                'recommended_action': 'submit_sql', 'clarification_question': '',
                'evidence_used': ['schema'], 'repair_target_slot': ''})
        elif 'action submit_sql' in str(payload['messages']):
            content = json.dumps({'action': 'submit_sql', 'arguments': {'sql': 'SELECT 1 AS value'}})
        else:
            content = json.dumps({'sql': 'SELECT 1 AS value'})
        usage = {} if behavior['unknown'] else {'prompt_tokens': 10, 'completion_tokens': 5}
        body = {'choices': [{'message': {'content': content}, 'finish_reason': 'stop'}], 'usage': usage}
        response = requests.Response()
        response.status_code = 200
        response.encoding = 'utf-8'
        response._content = ('data: ' + json.dumps(body) + '\n\ndata: [DONE]\n\n').encode()
        return response
    monkeypatch.setattr(requests.sessions.Session, 'request', http)
    return calls, behavior


def test_all_three_real_caller_stages_are_durably_accounted(tmp_path, local_transport):
    calls, _ = local_transport
    summary = smoke.run(tmp_path / 'probe', 'deepseek-v4-flash')
    assert summary['state'] == 'protocol_check_passed_not_benchmark_accuracy'
    assert len(calls) == summary['starts'] == summary['receipts'] == 3
    assert summary['input_tokens'] == 30 and summary['output_tokens'] == 15
    assert summary['unknown_usage'] == summary['unmatched_requests'] == 0
    assert summary['accuracy_estimate'] is None and summary['formal_holds_unchanged']


def test_prompt_only_probe_omits_only_the_provider_format_contract(tmp_path, local_transport):
    calls, _ = local_transport
    summary = smoke.run(tmp_path / 'probe', 'deepseek-v4-flash', provider_json_mode=False,
                        stages=('interactive_action',))
    assert summary['state'] == 'protocol_check_passed_not_benchmark_accuracy'
    assert len(calls) == 1 and 'response_format' not in calls[0]
    assert len(list((tmp_path / 'probe/visible-replies').glob('*.json'))) == 1
    assert len(list((tmp_path / 'probe/request-snapshots').glob('*.json'))) == 1


def test_original_model_cycle_stop_cannot_be_reset_by_new_probe_directory(tmp_path, local_transport):
    calls, _ = local_transport
    path = tmp_path / 'original-plan.json'
    path.write_text(json.dumps({'model': 'deepseek-v4-flash', 'observed_stop_usd': 350,
                               'reserve_usd': 20, 'opening_quota': {'total_used': 0}}))
    with pytest.raises(ValueError, match='cumulative model-cycle stop'):
        smoke.run(tmp_path / 'probe', 'deepseek-v4-flash', cycle_plan_path=path)
    assert not calls and not (tmp_path / 'probe').exists()


def test_bad_protocol_stops_stages_instead_of_restarting_a_task(tmp_path, local_transport):
    calls, behavior = local_transport
    behavior['malformed'] = True
    summary = smoke.run(tmp_path / 'probe', 'gpt-5.6-terra')
    assert len(calls) == summary['starts'] == summary['receipts'] == 2
    assert summary['state'] == 'failed' and len(summary['stages']) == 1
    assert summary['stages'][0]['error_type'] == 'StructuredOutputError'


def test_unknown_usage_stops_after_the_first_request(tmp_path, local_transport):
    calls, behavior = local_transport
    behavior.update(malformed=True, unknown=True)
    summary = smoke.run(tmp_path / 'probe', 'claude-sonnet-5')
    assert len(calls) == summary['receipts'] == summary['unknown_usage'] == 1
    assert summary['state'] == 'accounting_or_transport_review_required'


def test_existing_run_directory_is_never_resumed_or_overwritten(tmp_path):
    with pytest.raises(ValueError, match='fresh diagnostic'):
        smoke.run(tmp_path, 'deepseek-v4-flash')


def test_reserve_rejects_before_output_or_model_requests(tmp_path, local_transport, monkeypatch):
    calls, _ = local_transport
    monkeypatch.setattr(smoke.formal, 'query_quota', lambda: {'total_available': 20 * 500000})
    with pytest.raises(ValueError, match='physical reserve'):
        smoke.run(tmp_path / 'probe', 'deepseek-v4-flash')
    assert not calls and not (tmp_path / 'probe').exists()


def test_replay_preserves_the_absence_of_a_token_cap_and_executes_no_tools(tmp_path, local_transport):
    calls, _ = local_transport
    saved = tmp_path / 'request.json'
    saved.write_text(json.dumps({'model': 'deepseek-v4-flash', 'stream': True,
        'response_format': {'type': 'json_object'}, 'messages': [
            {'role': 'user', 'content': 'Return JSON with action submit_sql and arguments.sql.'}]}), encoding='utf-8')
    result = smoke.run(tmp_path / 'replay', 'deepseek-v4-flash', saved)
    assert result['state'] == 'protocol_check_passed_not_benchmark_accuracy'
    assert len(calls) == 1 and 'max_tokens' not in calls[0] and not calls[0].get('tools')
    assert [row['stage'] for row in result['stages']] == ['historical_action_context']
    manifest = json.loads((tmp_path / 'replay/manifest.json').read_text())
    assert manifest['original_max_tokens'] is None and manifest['maximum_actual_requests'] == 2


def test_replay_cannot_silently_switch_the_requested_model(tmp_path, local_transport):
    calls, _ = local_transport
    saved = tmp_path / 'request.json'
    saved.write_text(json.dumps({'model': 'deepseek-v4-flash', 'messages': []}), encoding='utf-8')
    with pytest.raises(ValueError, match='original requested model'):
        smoke.run(tmp_path / 'replay', 'gpt-5.6-terra', saved)
    assert not calls
