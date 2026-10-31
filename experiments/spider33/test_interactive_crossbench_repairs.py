import json
from unittest.mock import patch
from unittest.mock import Mock

import pytest

from tableflow.extraction.agents.interactive_sql_agent import (
    ExternalFeedbackRepairPolicy, InteractiveExtractionTurn, InteractiveSQLAgent, _Session,
)


def agent():
    return InteractiveSQLAgent(model='offline-test', api_base='http://forbidden.invalid/v1', api_key='dummy',
        external_feedback_repair=ExternalFeedbackRepairPolicy(enabled=True, require_plan=True))


def turn(response, action='execute_sql'):
    return InteractiveExtractionTurn(task_id='generic', mode='interactive', phase=1,
        objective='List the customers', feedback='execution feedback', allowed_actions=('submit_sql',),
        action_descriptions={}, history=({'phase': 1, 'action': action,
            'arguments': {'sql': 'SELECT id FROM customers'}, 'response': response},))


def test_execute_error_preserves_public_error_without_failed_submission_fingerprint():
    instance, session = agent(), _Session(messages=[])
    packet = instance._repair_packet(turn({'success': False, 'error': 'column id does not exist'}), session)
    assert packet['failure_class'] == 'execution_binding'
    assert packet['execution_message'] == 'column id does not exist'
    assert packet['source_action'] == 'execute_sql'
    assert not session.failed_sql_fingerprints


def test_execute_error_does_not_add_planning_call_or_submit_on_behalf_of_model():
    instance = agent()
    with patch.object(instance, '_request_external_repair_plan', side_effect=AssertionError('No extra planning')):
        with patch.object(instance, '_request_decision', return_value=(
                {'action': 'submit_sql', 'arguments': {'sql': 'SELECT customer_id FROM customers'}},
                instance._empty_usage())) as request:
            decision = instance.next_action(turn({'success': False, 'error': 'column id does not exist'}))
    assert request.call_count == 1
    assert decision.arguments['sql'] == 'SELECT customer_id FROM customers'


def test_successful_execute_does_not_create_repair():
    assert agent()._repair_packet(turn({'success': True, 'error': None}), _Session(messages=[])) == {
        'failure_class': 'none'}


def test_readonly_tool_boundary_does_not_become_business_semantic_rule():
    packet = agent()._repair_packet(turn({'success': False, 'error': 'Only SELECT queries allowed in execute_sql'}),
                                   _Session(messages=[]))
    assert packet['failure_class'] == 'execution_tool_boundary'


def test_context_delta_keeps_changes_and_clearings_but_omits_unchanged_fields():
    instance = agent()
    contract = {'source': 'public', 'definition': 'original'}
    session = _Session(messages=[], semantic_contract=contract,
        sent_context_fingerprints={'semantic_contract': instance._context_fingerprint(contract),
                                  'grounded_query_spec': instance._context_fingerprint({})})
    first = instance._runtime_feedback(turn({'success': True}), session)
    assert 'semantic_contract' not in first
    assert 'repair_packet' not in first
    session.semantic_contract = {'source': 'user_answer', 'definition': 'updated'}
    updated = json.loads(instance._runtime_feedback(turn({'success': True}), session).split('\n', 1)[1])
    assert updated['semantic_contract'] == session.semantic_contract
    assert 'semantic_contract' not in instance._runtime_feedback(turn({'success': True}), session)
    session.semantic_contract = {}
    cleared = json.loads(instance._runtime_feedback(turn({'success': True}), session).split('\n', 1)[1])
    assert cleared['semantic_contract'] == {}


@pytest.mark.parametrize('status,text', [(401, 'invalid token'), (403, 'quota'),
                                       (400, 'invalid request schema')])
def test_permanent_provider_failures_are_not_retried(status, text):
    instance = agent()
    response = Mock(status_code=status, text=text)
    with patch('tableflow.extraction.agents.interactive_sql_agent.requests.post', return_value=response) as post:
        with pytest.raises(RuntimeError):
            instance._request_json([], max_tokens=20)
    assert post.call_count == 1


def test_malformed_stream_does_not_issue_another_paid_request():
    response = Mock(status_code=200, text='data: {not-json}\ndata: [DONE]')
    response.json.side_effect = ValueError('SSE')
    with patch('tableflow.extraction.agents.interactive_sql_agent.requests.post', return_value=response) as post:
        with pytest.raises(RuntimeError, match='usage may be unknown'):
            agent()._request_json([], max_tokens=20)
    assert post.call_count == 1


def test_error_preview_redacts_configured_and_incidental_credentials():
    instance = agent()
    preview = instance._safe_response_preview('dummy Bearer hidden-token sk-other-key unavailable')
    assert 'dummy' not in preview
    assert 'hidden-token' not in preview
    assert 'sk-other-key' not in preview
    assert 'unavailable' in preview
