"""SSE readers must finish at DONE and retain the final usage packet."""

from pathlib import Path
import sys

import pytest
import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[4] / 'experiments/bird_interact'))
from runtime_common import buffer_sse_until_done, completion_body


def test_keepalive_socket_is_not_read_after_done():
    response = requests.Response()
    response.headers['content-type'] = 'text/event-stream'
    closed = []
    response.close = lambda: closed.append(True)
    def lines(**kwargs):
        yield b'data: {"model":"m","choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}'
        yield b'data: {"usage":{"prompt_tokens":4,"completion_tokens":2},"choices":[]}'
        yield b'data: [DONE]'
        raise AssertionError('Must not wait for HTTP EOF or keep-alive pings after DONE')
    response.iter_lines = lines
    buffer_sse_until_done(response)
    body = completion_body(response)
    assert closed and body['choices'][0]['message']['content'] == 'ok'
    assert body['usage']['completion_tokens'] == 2


def test_non_sse_json_is_untouched():
    response = requests.Response()
    response.headers['content-type'] = 'application/json'
    response._content = b'{"ok":true}'
    buffer_sse_until_done(response)
    assert response.json() == {'ok': True}


def test_stream_read_exception_closes_socket_without_fake_completion():
    response = requests.Response()
    response.headers['content-type'] = 'text/event-stream'
    closed = []
    response.close = lambda: closed.append(True)
    def lines(**kwargs):
        yield b'data: {"choices":[]}'
        raise requests.ReadTimeout('No terminal completion')
    response.iter_lines = lines
    with pytest.raises(requests.ReadTimeout):
        buffer_sse_until_done(response)
    assert closed and response._content is False
