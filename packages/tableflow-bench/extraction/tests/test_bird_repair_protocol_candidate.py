"""A malformed internal repair plan must not become a fabricated SQL answer."""

import importlib.util
import json
from pathlib import Path
import sys
import types

import pytest
import requests

ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT / 'experiments'))
import stage_bird_protocol_candidate as staging


@pytest.fixture(scope='module')
def candidate(tmp_path_factory):
    source = ROOT / 'src'
    destination = tmp_path_factory.mktemp('candidate-parent') / 'source'
    staging.stage(source, destination)
    prefix = '_bird_protocol_test_candidate'
    extraction = destination / 'tableflow/extraction'
    for name, path in ((prefix, extraction), (prefix + '.agents', extraction / 'agents'),
                       (prefix + '.core', extraction / 'core')):
        package = types.ModuleType(name)
        package.__path__ = [str(path)]
        sys.modules[name] = package
    name = prefix + '.agents.interactive_sql_agent'
    spec = importlib.util.spec_from_file_location(name, destination / staging.MODULE)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def response(body, status=200):
    value = requests.Response()
    value.status_code = status
    value._content = json.dumps(body).encode()
    return value


def completion(content='', *, known=True, finish='length'):
    body = {'choices': [{'message': {'content': content}, 'finish_reason': finish}]}
    if known:
        body['usage'] = {'prompt_tokens': 10, 'completion_tokens': 500,
                         'prompt_tokens_details': {'cached_tokens': 8}}
    return response(body)


def agent_turn(candidate):
    agent = candidate.InteractiveSQLAgent(model='test', api_base='http://offline.invalid/v1', api_key='not-real')
    agent._MAX_TRANSIENT_REQUEST_RETRIES = 0
    turn = candidate.InteractiveExtractionTurn(task_id='public-example', mode='interactive', phase=1,
        objective='List account IDs.', feedback='SQL was rejected.',
        allowed_actions=('ask_user', 'submit_sql'), action_descriptions={})
    return agent, turn


def test_two_empty_truncated_plans_reach_existing_legal_fallback(candidate, monkeypatch):
    agent, turn = agent_turn(candidate)
    calls = []
    def post(*args, **kwargs):
        calls.append(kwargs['json'])
        return completion()
    monkeypatch.setattr(candidate.requests, 'post', post)
    plan, usage = agent._request_external_repair_plan([], turn, {'failure_class': 'execution_binding'})
    assert plan['recommended_action'] == 'submit_sql'
    assert plan['protocol_recovery']['extra_model_calls'] == 0
    assert plan['protocol_recovery']['answer_generated_by_fallback'] is False
    assert 'sql' not in plan
    assert len(calls) == 2 and all(call['max_tokens'] == 500 for call in calls)
    assert usage == {'input_tokens': 20, 'output_tokens': 1000, 'cached_input_tokens': 16}


def test_required_clarification_keeps_the_legal_action_and_contract_slot(candidate, monkeypatch):
    agent, turn = agent_turn(candidate)
    agent.external_feedback_repair = candidate.ExternalFeedbackRepairPolicy(
        enabled=True, require_clarification_for_generic_rejection=True)
    monkeypatch.setattr(candidate.requests, 'post', lambda *a, **k: completion('partial JSON {'))
    plan, _ = agent._request_external_repair_plan([], turn,
        {'failure_class': 'semantic_contract_gap',
         'grounded_query_spec': {'clarification_question': 'Which metric definition applies?'},
         'semantic_contract': {'required_slots': [{'name': 'metric'}]}})
    assert plan['recommended_action'] == 'ask_user'
    assert plan['repair_target_slot'] == 'metric'


def test_unavailable_legal_action_is_not_invented(candidate, monkeypatch):
    agent, turn = agent_turn(candidate)
    turn = candidate.InteractiveExtractionTurn(**{**turn.__dict__, 'allowed_actions': ('get_schema',)})
    monkeypatch.setattr(candidate.requests, 'post', lambda *a, **k: completion())
    with pytest.raises(ValueError, match='No protocol-safe'):
        agent._request_external_repair_plan([], turn, {'failure_class': 'execution_binding'})


def test_unknown_usage_is_not_masked_by_plan_recovery(candidate, monkeypatch):
    agent, turn = agent_turn(candidate)
    monkeypatch.setattr(candidate.requests, 'post', lambda *a, **k: completion(known=False))
    with pytest.raises(candidate.ModelJSONProtocolError) as error:
        agent._request_external_repair_plan([], turn, {'failure_class': 'execution_binding'})
    assert not error.value.usage_known


@pytest.mark.parametrize('status', [401, 402, 403, 429, 500, 503])
def test_http_errors_are_not_reclassified_as_recoverable_model_format(candidate, monkeypatch, status):
    agent, turn = agent_turn(candidate)
    monkeypatch.setattr(candidate.requests, 'post', lambda *a, **k: response({'error': 'unavailable'}, status))
    with pytest.raises(RuntimeError, match='model error'):
        agent._request_external_repair_plan([], turn, {'failure_class': 'execution_binding'})


def test_task_call_cap_still_propagates_without_fallback(candidate, monkeypatch):
    agent, turn = agent_turn(candidate)
    class BudgetExceeded(RuntimeError): pass
    def reject(*args, **kwargs): raise BudgetExceeded('20 calls exhausted')
    monkeypatch.setattr(candidate.requests, 'post', reject)
    with pytest.raises(BudgetExceeded):
        agent._request_external_repair_plan([], turn, {'failure_class': 'execution_binding'})


def test_action_output_failure_is_not_replaced_by_a_fake_tool_call(candidate, monkeypatch):
    agent, _ = agent_turn(candidate)
    monkeypatch.setattr(candidate.requests, 'post', lambda *a, **k: completion())
    with pytest.raises(candidate.ModelJSONProtocolError):
        agent._request_json([], max_tokens=4000)


def test_wide_plan_is_a_separate_declared_variant(tmp_path):
    destination = staging.stage(ROOT / 'src', tmp_path / 'wide', plan_output_limit=4000)
    assert staging.normalized_digest(destination / staging.MODULE) == staging.WIDE_SHA
    assert staging.normalized_digest(ROOT / 'src' / staging.MODULE) == staging.BASE_SHA


def test_unknown_plan_limit_does_not_create_a_snapshot(tmp_path):
    with pytest.raises(ValueError, match='declared'):
        staging.stage(ROOT / 'src', tmp_path / 'unknown', plan_output_limit=8000)
    assert not (tmp_path / 'unknown').exists()
