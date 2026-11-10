import json
from pathlib import Path

import pytest
import requests


@pytest.fixture
def policy(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[4] / 'experiments/spider33'))
    import cpu_overload_recovery_policy
    return cpu_overload_recovery_policy


def response(code=503, kind='new_api_error', error='system_cpu_overloaded', **extra):
    result = requests.Response()
    result.status_code = code
    result._content = json.dumps({'error': {'type': kind, 'code': error}, **extra}).encode()
    return result


@pytest.mark.parametrize('item', [
    response(401), response(429), response(500), response(error='other_error'),
    response(kind='evaluation_transport_stopped'), response(kind='evaluation_stopped'),
    response(usage={'input_tokens': 1}), response(choices=[{'message': {'content': 'partial'}}]),
])
def test_auth_quota_local_stop_or_possibly_executed_model_is_not_retryable(policy, item):
    assert not policy.is_cpu_overload(item)


def test_two_busy_receipts_then_success_all_consume_the_same_budget(policy):
    budget, events, stops, waits = {'limit': 20, 'used': 0}, [], [], []
    replies = iter([response(), response(), response(200)])
    def dispatch():
        budget['used'] += 1
        return next(replies)
    result = policy.bounded_dispatch(dispatch, budget=budget, record=events.append,
        stop_requested=lambda: False, stop_after_failure=stops.append, sleep=waits.append)
    assert result.status_code == 200 and budget['used'] == 3
    assert waits == [30, 60] and not stops
    assert len([r for r in events if r['event'] == 'cpu_overload_observed']) == 2


def test_no_twenty_first_request_even_if_retry_budget_remains(policy):
    budget, stops, waits = {'limit': 20, 'used': 19}, [], []
    def dispatch():
        budget['used'] += 1
        return response()
    policy.bounded_dispatch(dispatch, budget=budget, record=lambda _: None,
        stop_requested=lambda: False, stop_after_failure=stops.append, sleep=waits.append)
    assert budget['used'] == 20 and len(stops) == 1 and not waits


def test_external_stop_during_backoff_prevents_new_dispatch(policy):
    budget, state, stops = {'limit': 20, 'used': 0}, {'stop': False}, []
    def dispatch():
        budget['used'] += 1
        return response()
    def sleep(_):
        state['stop'] = True
    policy.bounded_dispatch(dispatch, budget=budget, record=lambda _: None,
        stop_requested=lambda: state['stop'], stop_after_failure=stops.append, sleep=sleep)
    assert budget['used'] == 1 and not stops


def test_repeated_overload_is_bounded_without_new_trial_or_model_allowance(policy):
    budget, stops, waits = {'limit': 20, 'used': 0}, [], []
    def dispatch():
        budget['used'] += 1
        return response()
    policy.bounded_dispatch(dispatch, budget=budget, record=lambda _: None,
        stop_requested=lambda: False, stop_after_failure=stops.append, sleep=waits.append)
    assert budget['used'] == 3 and len(stops) == 1 and waits == [30, 60]


def test_unaccounted_retry_cannot_silently_pass(policy):
    with pytest.raises(ValueError, match='exactly one'):
        policy.bounded_dispatch(lambda: response(), budget={'limit': 20, 'used': 0}, record=lambda _: None,
            stop_requested=lambda: False, stop_after_failure=lambda _: None, sleep=lambda _: None)
