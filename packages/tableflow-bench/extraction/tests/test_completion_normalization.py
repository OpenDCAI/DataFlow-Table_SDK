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
'''
    result = subprocess.run([sys.executable, '-c', script], cwd=ROOT, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
