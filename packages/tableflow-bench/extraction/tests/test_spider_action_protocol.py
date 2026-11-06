"""Project tool-envelope handling is shared across models, not SQL generation policy."""

import json
from unittest.mock import patch

import pytest
import requests

from tableflow_bench.extraction.spider2_dbt.runner import OurDbtGenerator


def response(content, **fields):
    value = requests.Response()
    value.status_code = 200
    value._content = json.dumps({'choices': [{'message': {'content': content, **fields}}],
        'usage': {'prompt_tokens': 10, 'completion_tokens': 5,
                  'prompt_tokens_details': {'cached_tokens': 8}}}).encode()
    return value


def generator():
    return OurDbtGenerator(model='future-model', api_base='http://offline.invalid/v1', api_key='dummy',
        dbt_executable='offline-dbt', transport_retries=0)


def test_partial_json_attempt_usage_is_included_after_retry_success():
    instance = generator()
    replies = [response('{"action":"finish","arguments":'),
               response('{"action":"finish","arguments":{"path":"out.duckdb"}}')]
    with patch('requests.post', side_effect=replies) as post:
        action, usage = instance._request_action([], {'finish'}, format_retries=1, max_tokens=None)
    assert action['action'] == 'finish' and post.call_count == 2
    assert usage == {'input_tokens': 20, 'output_tokens': 10, 'cached_input_tokens': 16}
    assert all('max_tokens' not in call.kwargs['json'] for call in post.call_args_list)


def test_terminal_json_failure_keeps_its_known_usage_in_the_exception_and_metadata():
    instance = generator()
    with patch('requests.post', return_value=response('{')):
        with pytest.raises(ValueError) as error:
            instance._request_action([], {'finish'})
    assert error.value.usage['input_tokens'] == 10
    assert instance.runtime_metadata['failed_action_protocol_usage']['output_tokens'] == 5


def test_final_answer_is_not_replaced_by_an_action_mentioned_in_reasoning():
    final = '{"action":"finish","arguments":{"path":"out.duckdb"}}'
    reasoning = 'One option is {"action":"read_file","arguments":{"path":"unused.md"}}.'
    with patch('requests.post', return_value=response(final, reasoning_content=reasoning)):
        action, _ = generator()._request_action([], {'read_file', 'finish'})
    assert action['action'] == 'finish'


def test_old_reasoning_only_compatible_envelope_still_requires_a_valid_action():
    text = '{"action":"finish","arguments":{"path":"out.duckdb"}}'
    with patch('requests.post', return_value=response('', reasoning_content=text)):
        action, _ = generator()._request_action([], {'finish'})
    assert action['action'] == 'finish'


@pytest.mark.parametrize('content', ['[]', 'null', '42'])
def test_non_object_json_is_a_visible_protocol_error_not_an_attribute_crash(content):
    with patch('requests.post', return_value=response(content)):
        with pytest.raises(ValueError):
            generator()._request_action([], {'finish'})
