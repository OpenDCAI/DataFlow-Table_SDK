"""Offline-tested policy primitive; not installed in any current transport."""

import time


def is_cpu_overload(response):
    if response.status_code != 503:
        return False
    try:
        body = response.json()
    except ValueError:
        return False
    if not isinstance(body, dict) or body.get('usage') is not None or body.get('choices'):
        return False
    error = body.get('error')
    return (isinstance(error, dict) and error.get('type') == 'new_api_error'
            and error.get('code') == 'system_cpu_overloaded')


def bounded_dispatch(dispatch, *, budget, record, stop_requested, stop_after_failure,
                     sleep=time.sleep, delays=(30, 60)):
    """Retry a busy response only through the SAME accounted dispatch boundary.

    The caller must journal every dispatch and suppress its usual first-error
    stop only for this exact error while this policy owns recovery. No existing
    transport is patched here. Unknown usage remains recorded, never free.
    """
    if (budget.get('limit') != 20 or type(budget.get('used')) is not int
            or len(delays) > 2 or any(delay < 0 or delay > 120 for delay in delays)):
        raise ValueError('Shared20 and at most two bounded backoffs required.')
    last = None
    for attempt in range(len(delays) + 1):
        if stop_requested() or budget['used'] >= budget['limit']:
            if last is None:
                raise RuntimeError('Stopped before another accounted request.')
            return last
        before = budget['used']
        last = dispatch()
        if budget['used'] != before + 1:
            raise ValueError('Every attempted request must consume exactly one shared budget slot.')
        if not is_cpu_overload(last):
            return last
        record({'event': 'cpu_overload_observed', 'attempt': attempt + 1,
                'shared_requests_used': budget['used'], 'usage_unknown_not_zero': True})
        if attempt == len(delays) or budget['used'] >= budget['limit']:
            stop_after_failure({'reason': 'bounded_cpu_recovery_exhausted', 'used': budget['used'], 'limit': 20})
            return last
        delay = delays[attempt]
        record({'event': 'cpu_overload_backoff', 'seconds': delay,
                'same_payload_required': True, 'additional_model_allowance': 0})
        sleep(delay)
    raise AssertionError('Bounded dispatch fell through.')
