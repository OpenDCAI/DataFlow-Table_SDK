import sys
from pathlib import Path

import pytest
import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[4] / 'experiments/spider33'))
from quota_read_recovery import guarded_snapshot, wait_for_dispatch_permission, QuotaReadUnavailable


def test_transient_account_read_pauses_then_resumes_without_model_retry():
    events, actions = [], []
    responses = [requests.ConnectTimeout('offline'), {'total_available': 100}]

    def fetch():
        item = responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    actual = guarded_snapshot(fetch, pause=lambda: actions.append('pause'), resume=lambda: actions.append('resume'),
        record=events.append, sleep=lambda seconds: actions.append(seconds))
    assert actual == {'total_available': 100}
    assert actions == ['pause', 60, 'resume']
    assert events[0]['model_request_retried'] is False


def test_persistent_failure_remains_paused_after_exactly_three_reads():
    attempts, actions = [], []

    def fetch():
        attempts.append(1)
        raise requests.ConnectTimeout('offline')

    with pytest.raises(QuotaReadUnavailable):
        guarded_snapshot(fetch, pause=lambda: actions.append('pause'), resume=lambda: actions.append('resume'),
                         record=lambda event: None, sleep=lambda seconds: actions.append(seconds))
    assert len(attempts) == 3 and actions == ['pause', 60, 'pause', 120, 'pause']


def test_authentication_error_is_not_repeated():
    response = requests.Response()
    response.status_code = 401
    error = requests.HTTPError(response=response)
    calls = []

    def fetch():
        calls.append(1)
        raise error

    with pytest.raises(QuotaReadUnavailable):
        guarded_snapshot(fetch, pause=lambda: None, resume=lambda: pytest.fail('Must not resume'),
            record=lambda event: None, sleep=lambda seconds: pytest.fail('Must not back off'))
    assert len(calls) == 1


def test_dispatch_waits_for_verified_resume_and_obeys_external_stop(tmp_path):
    marker = tmp_path / 'dispatch-pause.json'
    marker.write_text('{}')
    waits = []

    def resume_after_sleep(seconds):
        waits.append(seconds)
        marker.unlink()

    wait_for_dispatch_permission(tmp_path, sleep=resume_after_sleep)
    assert waits == [1]
    marker.write_text('{}')
    (tmp_path / 'stop-requested').write_text('{}')
    with pytest.raises(QuotaReadUnavailable, match='External stop'):
        wait_for_dispatch_permission(tmp_path, sleep=lambda seconds: pytest.fail('Must not wait'))
