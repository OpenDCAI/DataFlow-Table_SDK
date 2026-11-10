"""Working product integration with mocked HTTP; no paid calls or hidden data."""

import importlib.util
import json
from pathlib import Path
import sys
import types

import pytest
import requests


ROOT = Path(__file__).resolve().parents[4]


@pytest.fixture(scope='module')
def working():
    prefix = '_working_protocol_recovery'
    extraction = ROOT / 'src/tableflow/extraction'
    for name, path in ((prefix, extraction), (prefix + '.core', extraction / 'core'),
                       (prefix + '.agents', extraction / 'agents')):
        package = types.ModuleType(name)
        package.__path__ = [str(path)]
        sys.modules[name] = package
    name = prefix + '.agents.interactive_sql_agent'
    spec = importlib.util.spec_from_file_location(name, extraction / 'agents/interactive_sql_agent.py')
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def completion(content='{', *, known=True, finish='length', status=200):
    response = requests.Response()
    response.status_code = status
    body = {'choices': [{'message': {'content': content}, 'finish_reason': finish}]}
    if known:
        body['usage'] = {'prompt_tokens': 10, 'completion_tokens': 5,
                         'prompt_tokens_details': {'cached_tokens': 8}}
    response._content = json.dumps(body).encode()
    return response


def setup(working, monkeypatch, replies, **kwargs):
    instance = working.InteractiveSQLAgent(model='future-model', api_base='http://offline.invalid/v1',
        api_key='dummy', **kwargs)
    instance._MAX_TRANSIENT_REQUEST_RETRIES = 0
    turn = working.InteractiveExtractionTurn(task_id='generic', mode='interactive', phase=1,
        objective='List account IDs.', feedback='Candidate was rejected.',
        allowed_actions=('submit_sql', 'ask_user'), action_descriptions={})
    replies, calls = iter(replies), []
    def post(*args, **kwargs):
        calls.append(kwargs['json'])
        return next(replies)
    monkeypatch.setattr(working.requests, 'post', post)
    return instance, turn, calls


@pytest.mark.parametrize('contents', [('{', '{'), ('{}', '{}'), ('{', '{}'), ('{}', '{')])
def test_internal_plan_fallback_after_shared_two_call_allowance(working, monkeypatch, contents):
    agent, turn, calls = setup(working, monkeypatch, [completion(text) for text in contents])
    plan, usage = agent._request_external_repair_plan([], turn, {'failure_class': 'execution_binding'})
    assert len(calls) == 2 and [c['max_tokens'] for c in calls] == [500, 500]
    assert plan['recommended_action'] == 'submit_sql' and 'sql' not in plan
    assert plan['protocol_recovery']['answer_generated_by_fallback'] is False
    assert usage == {'input_tokens': 20, 'output_tokens': 10, 'cached_input_tokens': 16}


def test_required_clarification_survives_protocol_recovery(working, monkeypatch):
    agent, turn, calls = setup(working, monkeypatch, [completion(), completion()],
        external_feedback_repair=working.ExternalFeedbackRepairPolicy(
            enabled=True, require_clarification_for_generic_rejection=True))
    plan, _ = agent._request_external_repair_plan([], turn, {'failure_class': 'semantic_contract_gap',
        'grounded_query_spec': {'clarification_question': 'Which definition?'},
        'semantic_contract': {'required_slots': [{'name': 'metric'}]}})
    assert len(calls) == 2 and plan['recommended_action'] == 'ask_user'
    assert plan['repair_target_slot'] == 'metric'


@pytest.mark.parametrize('finish,expected', [('length', 4000), ('stop', 1200)])
def test_action_uses_explicit_ceiling_only_when_truncated(working, monkeypatch, finish, expected):
    valid = json.dumps({'action': 'submit_sql', 'arguments': {'sql': 'SELECT 1'}})
    agent, turn, calls = setup(working, monkeypatch,
        [completion(finish=finish), completion(valid, finish='stop')], format_retry_max_output_tokens=4000)
    action, usage = agent._request_decision([], turn)
    assert action['arguments']['sql'] == 'SELECT 1' and len(calls) == 2
    assert [c['max_tokens'] for c in calls] == [1200, expected]
    assert usage['input_tokens'] == 20


@pytest.mark.parametrize('contents', [('{', '{}'), ('{}', '{'), ('{', '{'), ('{}', '{}')])
def test_action_does_not_nest_shape_and_format_retries_or_invent_sql(working, monkeypatch, contents):
    agent, turn, calls = setup(working, monkeypatch, [completion(c) for c in contents])
    with pytest.raises(working.StructuredOutputError) as raised:
        agent._request_decision([], turn)
    assert len(calls) == 2 and raised.value.usage['input_tokens'] == 20


@pytest.mark.parametrize('entry', ['_request_decision', '_request_external_repair_plan'])
def test_unknown_usage_is_not_hidden_by_upper_layer_retries(working, monkeypatch, entry):
    agent, turn, calls = setup(working, monkeypatch, [completion(known=False)])
    with pytest.raises(working.StructuredOutputError) as raised:
        if entry == '_request_decision':
            agent._request_decision([], turn)
        else:
            agent._request_external_repair_plan([], turn, {'failure_class': 'execution_binding'})
    assert len(calls) == 1 and not raised.value.usage['usage_known']


def test_second_unknown_receipt_prevents_internal_fallback(working, monkeypatch):
    agent, turn, calls = setup(working, monkeypatch, [completion(), completion(known=False)])
    with pytest.raises(working.StructuredOutputError) as raised:
        agent._request_external_repair_plan([], turn, {'failure_class': 'execution_binding'})
    assert len(calls) == 2 and not raised.value.usage['usage_known']
    assert raised.value.usage['input_tokens'] == 10


def test_provider_error_envelope_never_becomes_a_plan(working, monkeypatch):
    reply = completion()
    reply._content = json.dumps({'error': {'message': 'unavailable'},
                                'usage': {'prompt_tokens': 10, 'completion_tokens': 5}}).encode()
    agent, turn, calls = setup(working, monkeypatch, [reply])
    with pytest.raises(working.StructuredOutputError) as raised:
        agent._request_external_repair_plan([], turn, {'failure_class': 'execution_binding'})
    assert len(calls) == 1 and raised.value.category == 'completion_envelope'
    assert raised.value.usage['input_tokens'] == 10


def test_shape_feedback_is_specific_without_copying_a_whole_reply(working, monkeypatch):
    valid = json.dumps({'action': 'ask_user', 'arguments': {'text': 'Which reporting period?'}})
    agent, turn, calls = setup(working, monkeypatch,
        [completion('{"action":"ask_user","arguments":{}}'), completion(valid)])
    agent._request_decision([], turn)
    prompt = str(calls[1]['messages'])
    assert 'ask_user requires a non-empty text argument' in prompt


@pytest.mark.parametrize('status', [401, 402, 403, 429, 503])
def test_http_errors_do_not_become_legal_repair_plans(working, monkeypatch, status):
    agent, turn, calls = setup(working, monkeypatch, [completion(status=status)])
    with pytest.raises(RuntimeError):
        agent._request_external_repair_plan([], turn, {'failure_class': 'execution_binding'})
    assert len(calls) == 1


def test_budget_exception_stops_before_retry_or_fallback(working, monkeypatch):
    agent, turn, calls = setup(working, monkeypatch, [])
    class BudgetExceeded(RuntimeError):
        pass
    def refuse(*args, **kwargs):
        raise BudgetExceeded('20 requests used')
    monkeypatch.setattr(working.requests, 'post', refuse)
    with pytest.raises(BudgetExceeded):
        agent._request_external_repair_plan([], turn, {'failure_class': 'execution_binding'})
    assert not calls


def test_retry_obeys_existing_call_budget_and_preserves_prior_receipt(working, monkeypatch):
    agent, turn, _ = setup(working, monkeypatch, [])
    calls = []
    class BudgetExceeded(RuntimeError):
        pass
    def post(*args, **kwargs):
        calls.append(kwargs['json'])
        if len(calls) == 1:
            return completion()
        raise BudgetExceeded('20 requests used')
    monkeypatch.setattr(working.requests, 'post', post)
    with pytest.raises(BudgetExceeded) as raised:
        agent._request_external_repair_plan([], turn, {'failure_class': 'execution_binding'})
    assert len(calls) == 2
    assert raised.value.previous_completion_usage['input_tokens'] == 10


def test_action_request_after_a_plan_has_an_explicit_user_side_action_contract(working, monkeypatch):
    final = json.dumps({'action': 'submit_sql', 'arguments': {'sql': 'SELECT 1'}})
    agent, turn, calls = setup(working, monkeypatch, [completion(final)])
    agent._request_decision([{'role': 'assistant', 'content': 'ExternalRepairPlan: a public diagnosis'}], turn)
    handoff = json.loads(calls[0]['messages'][-2]['content'])
    assert handoff['allowed_actions'] == list(turn.allowed_actions)
    assert handoff['required_response'] == {'action': 'one allowed action', 'arguments': {}}
    assert 'not another repair plan' in handoff['instruction']
    assert len(calls) == 1


def test_recovery_telemetry_is_preserved_for_audit_but_not_echoed_to_the_model(working, monkeypatch):
    valid = json.dumps({'action': 'submit_sql', 'arguments': {'sql': 'SELECT 2'}})
    agent, turn, calls = setup(working, monkeypatch, [completion(valid)],
        external_feedback_repair=working.ExternalFeedbackRepairPolicy(enabled=True))
    turn = working.InteractiveExtractionTurn(**{**turn.__dict__, 'history': ({'phase': 1,
        'action': 'submit_sql', 'arguments': {'sql': 'SELECT 1'}, 'response': {'passed': False}},)})
    plan = {'recommended_action': 'submit_sql', 'changed_assumption': 'Review the supplied public evidence.',
            'clarification_question': '', 'protocol_recovery': {'answer_generated_by_fallback': False}}
    monkeypatch.setattr(agent, '_request_external_repair_plan', lambda *a: (plan, agent._empty_usage()))
    decision = agent.next_action(turn)
    assert decision.repair_metadata['external_repair_plan']['protocol_recovery'] == plan['protocol_recovery']
    assert 'protocol_recovery' not in str(calls[0]['messages'])
    assert len(calls) == 1


def test_opt_in_complete_value_closure_is_visible_and_preserves_the_emitted_sql(working, monkeypatch):
    emitted = '{"action":"submit_sql","arguments":{"sql":"SELECT 1"'
    agent, turn, calls = setup(working, monkeypatch, [completion(emitted)], allow_eof_object_closure=True)
    decision = agent.next_action(turn)
    assert len(calls) == 1 and decision.arguments == {'sql': 'SELECT 1'}
    assert decision.usage['json_object_closures'] == 2
    assert decision.repair_metadata['serialization_recovery'] == {
        'closed_object_containers': 2, 'values_synthesized': False}
