"""SSE normalization must never drop tools or invent a successful finish."""

import importlib.util
import json
from pathlib import Path

import pytest
import requests


@pytest.fixture
def decoder():
    file = Path(__file__).resolve().parents[1] / 'scripts/run_extraction_baseline.py'
    spec = importlib.util.spec_from_file_location('stream_journal_test', file)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.decode_openai_stream


def response(chunks):
    result = requests.Response()
    result.status_code = 200
    result.encoding = 'utf-8'
    result.headers['content-type'] = 'text/event-stream'
    result._content = ('\n'.join('data: ' + json.dumps(c) for c in chunks) + '\ndata: [DONE]\n').encode()
    return result


def test_content_and_final_usage_are_preserved(decoder):
    r = response([{'id': 'x', 'model': 'm', 'choices': [{'delta': {'content': '{"ok":'}, 'index': 0}]},
                  {'choices': [{'delta': {'content': 'true}'}, 'index': 0, 'finish_reason': 'stop'}]},
                  {'choices': [], 'usage': {'prompt_tokens': 10, 'completion_tokens': 5}}])
    d = decoder(r)
    assert d['choices'][0]['message']['content'] == '{"ok":true}'
    assert d['usage']['completion_tokens'] == 5 and r.json() == d


def test_parallel_fragmented_tools_are_preserved(decoder):
    r = response([{'choices': [{'index': 0, 'delta': {'tool_calls': [
        {'index': 0, 'id': 'a', 'function': {'name': 'inspect', 'arguments': '{"x":'}},
        {'index': 1, 'id': 'b', 'function': {'name': 'submit', 'arguments': '{"sql":'}}]}}]},
        {'choices': [{'index': 0, 'delta': {'tool_calls': [
        {'index': 1, 'function': {'arguments': '"SELECT 1"}'}},
        {'index': 0, 'function': {'arguments': '1}'}}]}, 'finish_reason': 'tool_calls'}]}])
    d = decoder(r)
    calls = d['choices'][0]['message']['tool_calls']
    assert [c['id'] for c in calls] == ['a', 'b']
    assert calls[1]['function']['arguments'] == '{"sql":"SELECT 1"}'
    assert d['choices'][0]['finish_reason'] == 'tool_calls'


def test_truncation_finish_is_not_relabelled_success(decoder):
    d = decoder(response([{'choices': [{'index': 0, 'delta': {'content': 'partial'}, 'finish_reason': 'length'}]}]))
    assert d['choices'][0]['finish_reason'] == 'length'


@pytest.mark.parametrize('chunks', [[], [{'choices': [{'delta': {'content': 'incomplete'}}]}],
                                      [{'error': {'message': 'failed'}}]])
def test_incomplete_or_error_stream_is_not_accepted(decoder, chunks):
    with pytest.raises((ValueError, RuntimeError)):
        decoder(response(chunks))


def test_json_error_is_not_rewritten(decoder):
    r = requests.Response()
    r.status_code = 500
    r._content = b'{"error":{"code":"do_request_failed"}}'
    assert decoder(r)['error']['code'] == 'do_request_failed'


def test_sse_is_utf8_even_if_http_library_guesses_latin1(decoder):
    r = requests.Response()
    r.status_code = 200
    r.encoding = 'ISO-8859-1'
    text = '\u5317\u4eac'
    chunk = {'choices': [{'index': 0, 'delta': {'content': text}, 'finish_reason': 'stop'}]}
    r._content = ('data: ' + json.dumps(chunk, ensure_ascii=False) + '\n').encode('utf-8')
    assert decoder(r)['choices'][0]['message']['content'] == text


def test_live_http_stream_stops_at_done_instead_of_waiting_for_eof(decoder):
    r = requests.Response()
    r.headers['content-type'] = 'text/event-stream'
    closed = []
    r.close = lambda: closed.append(True)
    def lines(**kwargs):
        yield b'data: {"choices":[{"index":0,"delta":{"content":"ok"},"finish_reason":"stop"}]}'
        yield b'data: {"usage":{"prompt_tokens":2,"completion_tokens":1},"choices":[]}'
        yield b'data: [DONE]'
        raise AssertionError('Do not wait for keep-alive connection EOF')
    r.iter_lines = lines
    assert decoder(r)['usage']['completion_tokens'] == 1
    assert closed
