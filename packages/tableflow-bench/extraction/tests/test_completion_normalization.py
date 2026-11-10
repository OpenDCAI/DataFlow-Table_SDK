"""Provider-neutral response parsing; no benchmark data or network calls."""

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[4]
spec = importlib.util.spec_from_file_location('shared_model_output', ROOT / 'src/tableflow/extraction/core/model_output.py')
output = importlib.util.module_from_spec(spec)
spec.loader.exec_module(output)


@pytest.mark.parametrize('model', ['provider-a', 'provider-b', 'provider-c', 'future-model'])
def test_model_name_does_not_select_an_algorithm(model):
    raw = {'model': model, 'choices': [{'message': {'content': ' {"ok":true} '}, 'finish_reason': 'stop'}],
           'usage': {'prompt_tokens': 100, 'completion_tokens': 20, 'prompt_tokens_details': {'cached_tokens': 80}}}
    result = output.completion_response(raw)
    assert result['content'] == ' {"ok":true} ' and result['reported_model'] == model
    assert result['usage']['usage_known'] and result['usage']['cached_input_tokens'] == 80
    assert result['usage']['total_tokens'] == 120


def test_generic_token_aliases_and_cache_subset_are_not_double_counted():
    usage = output.completion_usage({'usage': {'input_tokens': '100', 'output_tokens': '20',
                                              'prompt_cache_hit_tokens': 80}})
    assert usage['usage_known'] and usage['cached_input_known']
    assert usage['input_tokens'] == 100 and usage['total_tokens'] == 120


@pytest.mark.parametrize('usage', [None, {}, {'prompt_tokens': 3}, {'completion_tokens': 3},
    {'prompt_tokens': True, 'completion_tokens': 2}, {'prompt_tokens': -1, 'completion_tokens': 2},
    {'prompt_tokens': 1.5, 'completion_tokens': 2}, {'prompt_tokens': 'NaN', 'completion_tokens': 2}])
def test_missing_or_invalid_usage_is_explicitly_unknown(usage):
    assert not output.completion_usage({'usage': usage})['usage_known']


def test_real_zero_usage_is_not_confused_with_missing_usage():
    assert output.completion_usage({'usage': {'prompt_tokens': 0, 'completion_tokens': 0}})['usage_known']


@pytest.mark.parametrize('finish', ['length', 'stop', None])
def test_partial_body_is_preserved_not_closed_or_presented_as_valid_json(finish):
    text = '{"action":"submit_sql","arguments":{"sql":"SELECT'
    result = output.completion_response({'choices': [{'message': {'content': text}, 'finish_reason': finish}]})
    assert result['content'] == text and result['finish_reason'] == finish
    with pytest.raises(ValueError):
        output.json_object(result['content'])


@pytest.mark.parametrize('body', [None, {}, {'choices': []}, {'choices': [None]},
    {'choices': [{'message': { 'content': ['unexpected block']}}]}])
def test_invalid_envelope_is_not_silently_successful(body):
    with pytest.raises(ValueError):
        output.completion_response(body)


def test_both_real_callers_use_shared_normalization_without_network():
    script = '''
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import requests
import tableflow
tableflow.__path__.insert(0, str(Path('src/tableflow').resolve()))
from tableflow.extraction.agents.openai_sql_agent import OpenAISQLAgent
from tableflow.extraction.agents.interactive_sql_agent import InteractiveSQLAgent
import tableflow.extraction.core.model_output as shared
assert Path(shared.__file__).resolve() == Path('src/tableflow/extraction/core/model_output.py').resolve()
for model in ('provider-a', 'provider-b', 'future-model'):
    response = requests.Response()
    response.status_code = 200
    response._content = json.dumps({'choices': [{'message': {'content': json.dumps({'sql': 'SELECT 1'})},
        'finish_reason': 'stop'}], 'usage': {'prompt_tokens': 10, 'completion_tokens': 5,
        'prompt_tokens_details': {'cached_tokens': 8}}}).encode()
    direct = OpenAISQLAgent(SimpleNamespace(model_name=model, fast_request_timeout_seconds=1),
        api_base='http://offline.invalid', api_key='dummy')
    interactive = InteractiveSQLAgent(model=model, api_base='http://offline.invalid', api_key='dummy')
    interactive._MAX_TRANSIENT_REQUEST_RETRIES = 0
    with patch('requests.post', return_value=response) as mocked:
        reply = direct._chat([])
        payload, usage = interactive._request_json([], max_tokens=500)
        assert mocked.call_count == 2
        assert reply['usage']['usage_known'] and reply['usage']['cached_input_tokens'] == 8
        assert payload == {'sql': 'SELECT 1'}
        assert usage == {'input_tokens': 10, 'output_tokens': 5, 'cached_input_tokens': 8}
        assert all(c.kwargs['json']['model'] == model for c in mocked.call_args_list)
    direct.config.format_retry_max_output_tokens = 4000
    for finish, expected in [('length', 4000), ('stop', 1200)]:
        broken = requests.Response()
        broken.status_code = 200
        broken._content = json.dumps({'choices': [{'message': {'content': '{'}, 'finish_reason': finish}],
            'usage': {'input_tokens': 10, 'output_tokens': 5, 'prompt_cache_hit_tokens': 8}}).encode()
        with patch('requests.post', side_effect=[broken, response]) as mocked:
            reply = direct._chat([])
        assert [call.kwargs['json']['max_tokens'] for call in mocked.call_args_list] == [1200, expected]
        assert reply['usage']['input_tokens'] == 20 and reply['usage']['output_tokens'] == 10
        assert reply['usage']['model_requests'] == 2
        assert direct._sum_usage([reply['usage']])['sdk_num_turns'] == 2
        with patch('requests.post', side_effect=[broken, broken]) as mocked:
            try:
                direct._chat([])
                raise AssertionError('No answer may be fabricated from two invalid replies')
            except shared.StructuredOutputError as error:
                assert error.usage['input_tokens'] == 20
        assert mocked.call_count == 2
    direct.config.allow_eof_object_closure = True
    broken = requests.Response()
    broken.status_code = 200
    broken._content = json.dumps({'choices': [{'message': {'content': '{"sql":"SELECT 1"'},
        'finish_reason': 'stop'}], 'usage': {'prompt_tokens': 10, 'completion_tokens': 5}}).encode()
    with patch('requests.post', return_value=broken) as mocked:
        reply = direct._chat([])
    assert mocked.call_count == 1 and json.loads(reply['content']) == {'sql': 'SELECT 1'}
    assert reply['usage']['json_object_closures'] == 1
'''
    result = subprocess.run([sys.executable, '-c', script], cwd=ROOT, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def body(content, finish='stop', known=True):
    result = {'choices': [{'message': {'content': content}, 'finish_reason': finish}]}
    if known:
        result['usage'] = {'prompt_tokens': 10, 'completion_tokens': 5,
                           'prompt_tokens_details': {'cached_tokens': 8}}
    return result


@pytest.mark.parametrize('finish,expected', [('length', 4000), ('stop', 500), (None, 500)])
def test_one_retry_widens_only_a_confirmed_length_finish(finish, expected):
    replies = iter([body('{', finish), body('{"ok":true}')])
    calls = []
    def request(messages, limit):
        calls.append((messages, limit))
        return next(replies)
    payload, reply = output.request_json_completion(request, [], max_tokens=500, retry_max_tokens=4000)
    assert payload == {'ok': True} and len(calls) == 2
    assert [c[1] for c in calls] == [500, expected]
    assert reply['usage']['input_tokens'] == 20 and reply['usage']['output_tokens'] == 10
    assert reply['usage']['cached_input_tokens'] == 16 and reply['usage']['usage_known']
    assert len(reply['usage']['attempt_usage']) == 2


def test_repeated_format_failure_retains_both_billed_attempts():
    calls = []
    def request(messages, limit):
        calls.append(limit)
        return body('{"sql":"PRIVATE_UNFINISHED', 'length')
    with pytest.raises(output.StructuredOutputError) as raised:
        output.request_json_completion(request, [], max_tokens=500)
    assert calls == [500, 500]
    assert raised.value.usage['input_tokens'] == 20 and raised.value.usage['usage_known']
    assert 'PRIVATE_UNFINISHED' not in str(raised.value)


def test_unknown_billed_usage_prevents_an_automatic_format_retry():
    calls = []
    def request(messages, limit):
        calls.append(limit)
        return body('{', known=False)
    with pytest.raises(output.StructuredOutputError) as raised:
        output.request_json_completion(request, [], max_tokens=500)
    assert calls == [500] and not raised.value.usage['usage_known']


def test_transport_or_budget_exception_is_not_swallowed_or_reclassified():
    calls = []
    class CallBudgetExceeded(RuntimeError): pass
    def request(messages, limit):
        calls.append(limit)
        if len(calls) == 1:
            return body('{')
        raise CallBudgetExceeded('Existing task budget prevents dispatch')
    with pytest.raises(CallBudgetExceeded) as raised:
        output.request_json_completion(request, [], max_tokens=500)
    assert raised.value.previous_completion_usage['input_tokens'] == 10


@pytest.mark.parametrize('raw', [{}, {'error': {'message': 'unavailable'}, 'usage': {'prompt_tokens': 3, 'completion_tokens': 0}}])
def test_bad_envelope_is_not_treated_as_a_recoverable_internal_plan(raw):
    with pytest.raises(output.StructuredOutputError) as raised:
        output.request_json_completion(lambda *a: raw, [], max_tokens=500)
    assert raised.value.category == 'completion_envelope'


def test_unfinished_outer_command_does_not_become_its_complete_inner_arguments():
    malformed = '{"action":"submit_sql","arguments":{"sql":"SELECT 1"}'
    with pytest.raises(output.StructuredOutputError):
        output.request_json_completion(lambda *a: body(malformed), [], max_tokens=500)


@pytest.mark.parametrize('limit', [True, 0, -1, 1.5])
def test_invalid_limit_is_rejected_before_any_call(limit):
    def unexpected(*args):
        pytest.fail('Invalid configuration must not dispatch a model call.')
    with pytest.raises(ValueError):
        output.request_json_completion(unexpected, [], max_tokens=500, retry_max_tokens=limit)


def test_usage_aggregation_requires_at_least_one_receipt():
    with pytest.raises(ValueError):
        output.combine_completion_usage([])


def test_provider_default_output_policy_is_not_replaced_by_an_our_only_token_cap():
    replies = iter([body('{', 'length'), body('{"ok":true}')])
    limits = []
    def request(messages, limit):
        limits.append(limit)
        return next(replies)
    payload, _ = output.request_json_completion(request, [], max_tokens=None, retry_max_tokens=4000)
    assert payload == {'ok': True} and limits == [None, None]
