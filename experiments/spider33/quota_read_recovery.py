"""Bounded read-only quota recovery; model dispatch pauses independently."""

import time
from pathlib import Path


class QuotaReadUnavailable(RuntimeError):
    pass


def guarded_snapshot(fetch, *, pause, resume, record, delays=(60, 120), sleep=time.sleep):
    if len(delays) > 2 or any(type(delay) not in (int, float) or not 0 <= delay <= 120 for delay in delays):
        raise ValueError('At most two bounded quota-read backoffs are allowed')
    for attempt in range(len(delays) + 1):
        try:
            value = fetch()
        except Exception as exc:
            status = getattr(getattr(exc, 'response', None), 'status_code', None)
            record({'event': 'quota_read_failed', 'attempt': attempt + 1,
                    'error_type': type(exc).__name__, 'http_status': status,
                    'model_request_retried': False, 'new_model_dispatch_paused': True})
            pause()
            if status in {401, 402, 403} or attempt == len(delays):
                raise QuotaReadUnavailable('Quota remains unverified; keep new model dispatch paused') from exc
            sleep(delays[attempt])
        else:
            resume()
            return value
    raise AssertionError('Bounded quota loop fell through')


def wait_for_dispatch_permission(output, *, maximum_wait_seconds=300, sleep=time.sleep, clock=time.monotonic):
    root = Path(output)
    deadline = clock() + maximum_wait_seconds
    while (root / 'dispatch-pause.json').exists():
        if (root / 'stop-requested').exists():
            raise QuotaReadUnavailable('External stop arrived while model dispatch was paused')
        if clock() >= deadline:
            raise QuotaReadUnavailable('Quota pause expired before a new model request')
        sleep(1)
