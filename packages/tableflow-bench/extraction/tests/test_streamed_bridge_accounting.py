"""No paid requests: preserve streamed tools and accounting independently of text."""

import json
from pathlib import Path
import sys

import pytest
import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[4] / 'experiments/bird_interact'))
from runtime_common import AccountedTransport, audit, completion_body
from probe_cli_step_budget import bridge_response


def stream(frames):
    response = requests.Response()
    response.status_code = 200
    response.headers['content-type'] = 'text/event-stream'
    response._content = ('\n\n'.join('data: ' + json.dumps(row) for row in frames)
                         + '\n\ndata: [DONE]\n').encode()
    return response


def test_fragmented_parallel_tools_keep_ids_arguments_and_usage_without_visible_text():
    frames = [
        {'id': 'demo', 'model': 'generic', 'choices': [{'index': 0, 'delta': {'tool_calls': [
            {'index': 1, 'id': 'second', 'type': 'function', 'function': {'name': 'inspect', 'arguments': '{'}},
            {'index': 0, 'id': 'first', 'type': 'function', 'function': {'name': 'shell_', 'arguments': '{"cmd":'}}]}}]},
        {'choices': [{'index': 0, 'delta': {'reasoning_content': 'NOT_AN_ANSWER', 'tool_calls': [
            {'index': 0, 'function': {'name': 'command', 'arguments': '"pwd"}'}},
            {'index': 1, 'function': {'arguments': '}'}}]}, 'finish_reason': 'tool_calls'}]},
        {'choices': [], 'usage': {'prompt_tokens': 20, 'completion_tokens': 10}},
    ]
    response = stream(frames)
    body = completion_body(response)
    assert body == response.json()
    assert body['id'] == 'demo' and body['model'] == 'generic'
    assert body['usage']['completion_tokens'] == 10
    message = body['choices'][0]['message']
    assert message['content'] is None and 'reasoning_content' not in message
    assert message['tool_calls'] == [
        {'id': 'first', 'type': 'function', 'function': {'name': 'shell_command', 'arguments': '{"cmd":"pwd"}'}},
        {'id': 'second', 'type': 'function', 'function': {'name': 'inspect', 'arguments': '{}'}},
    ]
    assert body['choices'][0]['finish_reason'] == 'tool_calls'


def test_choice_text_is_not_concatenated_across_candidates():
    response = stream([{'choices': [
        {'index': 1, 'delta': {'content': 'alternative'}},
        {'index': 0, 'delta': {'content': '{'}}]},
        {'choices': [{'index': 0, 'delta': {'content': '}'}, 'finish_reason': 'stop'}]}])
    body = completion_body(response)
    assert [c['message']['content'] for c in body['choices']] == ['{}', 'alternative']


@pytest.mark.parametrize('delta', [{}, {'reasoning_content': 'private'}, {'refusal': 'Cannot comply'}])
def test_no_visible_answer_does_not_discard_a_known_bill(delta):
    response = stream([{'choices': [{'index': 0, 'delta': delta, 'finish_reason': 'length'}]},
                       {'choices': [], 'usage': {'prompt_tokens': 11, 'completion_tokens': 4000}}])
    body = completion_body(response)
    assert response.json() == body and body['usage']['completion_tokens'] == 4000
    assert body['choices'][0]['message']['content'] is None
    assert body['choices'][0]['finish_reason'] == 'length'


def test_partial_arguments_are_not_completed_or_repaired_by_normalization():
    response = stream([{'choices': [{'delta': {'tool_calls': [
        {'index': 0, 'id': 'call', 'function': {'name': 'shell', 'arguments': '{"sql":'}}]},
        'finish_reason': 'length'}]}])
    body = completion_body(response)
    assert body['choices'][0]['message']['tool_calls'][0]['function']['arguments'] == '{"sql":'
    assert body['choices'][0]['finish_reason'] == 'length'


def test_error_envelope_and_trailing_usage_take_priority_over_partial_tools():
    response = stream([{'choices': [{'delta': {'content': 'partial'}}]},
                       {'error': {'type': 'unavailable'}},
                       {'usage': {'prompt_tokens': 20, 'completion_tokens': 3}}])
    body = completion_body(response)
    assert body['error']['type'] == 'unavailable' and body['usage']['completion_tokens'] == 3
    assert 'choices' not in body


def test_bridge_adapter_leaves_non_json_error_for_production_validation():
    response = requests.Response()
    response.status_code = 502
    response._content = b'upstream unavailable'
    response.headers['content-type'] = 'text/plain'
    converted = bridge_response(response, 'http://offline.invalid/v1/chat/completions')
    assert converted.status_code == 502 and converted.content == response.content
    assert converted.headers['content-type'] == 'text/plain'


def test_plain_json_completion_is_unchanged():
    response = requests.Response()
    response._content = b'{"usage":{"completion_tokens":7},"choices":[]}'
    assert completion_body(response) == response.json()


def test_reasoning_only_receipt_is_known_not_free_or_automatically_retried(tmp_path):
    transport = AccountedTransport(tmp_path / 'agent', tmp_path, 'http://offline.invalid', 'dummy',
                                   'agent', 20, 'task', 'arm')
    calls = []
    def request(*args, **kwargs):
        calls.append(kwargs)
        return stream([{'choices': [{'delta': {'reasoning_content': 'private'}, 'finish_reason': 'length'}]},
                       {'choices': [], 'usage': {'prompt_tokens': 10, 'completion_tokens': 4000}}])
    transport.original_request = request
    body = transport.call({'model': 'generic'}).json()
    assert len(calls) == 1 and body['usage']['completion_tokens'] == 4000
    ledger = audit(tmp_path)
    assert ledger['starts'] == ledger['receipts'] == 1
    assert ledger['unknown_usage'] == 0 and ledger['tokens']['output'] == 4000
    assert not (tmp_path / 'dispatch-stop.json').exists()
