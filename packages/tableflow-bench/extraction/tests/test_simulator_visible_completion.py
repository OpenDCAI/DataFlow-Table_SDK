"""Simulator recovery changes only the declared output window on one narrow failure."""

import json
from pathlib import Path
import sys

import pytest
import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[4] / 'experiments/bird_interact'))
from native_simulator_host import visible_completion


def reply(text, finish='stop', usage=True, status=200):
    response = requests.Response()
    response.status_code = status
    response._content = json.dumps({'choices': [{'message': {'content': text,
        'reasoning_content': 'NEVER_A_USER_ANSWER'}, 'finish_reason': finish}],
        **({'usage': {'prompt_tokens': 3, 'completion_tokens': 500}} if usage else {})}).encode()
    return response


def test_successful_official_reply_uses_unchanged_payload_and_no_retry():
    payload = {'max_tokens': 500, 'messages': [{'role': 'user', 'content': 'original prompt'}]}
    calls = []
    def call(body, **kwargs):
        calls.append(body)
        return reply(' official text ')
    assert visible_completion(call, payload, retry_max_tokens=4000) == 'official text'
    assert calls == [payload]


def test_only_one_known_length_retry_preserves_prompt_and_never_uses_reasoning():
    payload = {'max_tokens': 500, 'messages': [{'role': 'user', 'content': 'original prompt'}]}
    calls = []
    def call(body, **kwargs):
        calls.append(body)
        return reply(None, 'length') if len(calls) == 1 else reply('actual visible response')
    assert visible_completion(call, payload, retry_max_tokens=4000) == 'actual visible response'
    assert calls == [payload, {**payload, 'max_tokens': 4000}]


@pytest.mark.parametrize('finish,usage,limit', [('stop', True, 4000), ('length', False, 4000), ('length', True, None)])
def test_other_empty_failures_are_not_retried(finish, usage, limit):
    calls = []
    def call(body, **kwargs):
        calls.append(body)
        return reply(None, finish, usage)
    with pytest.raises(RuntimeError):
        visible_completion(call, {'max_tokens': 500}, retry_max_tokens=limit)
    assert len(calls) == 1


def test_repeated_empty_length_stops_after_two_accountable_calls():
    calls = []
    def call(body, **kwargs):
        calls.append(body)
        return reply(None, 'length')
    with pytest.raises(RuntimeError):
        visible_completion(call, {'max_tokens': 500}, retry_max_tokens=4000)
    assert len(calls) == 2


def test_http_failure_is_not_hidden_or_retried():
    with pytest.raises(requests.HTTPError):
        visible_completion(lambda *args, **kwargs: reply(None, status=403),
                           {'max_tokens': 500}, retry_max_tokens=4000)
