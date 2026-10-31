"""Our-only task selection and stale/shared balance safety, with no network."""

from datetime import datetime, timedelta, timezone
import importlib
from pathlib import Path

import pytest


@pytest.fixture
def modules(monkeypatch):
    root = Path(__file__).resolve().parents[4]
    monkeypatch.syspath_prepend(str(root / 'experiments'))
    monkeypatch.syspath_prepend(str(root / 'experiments/bird_interact'))
    return importlib.import_module('run_claude_our_formal'), importlib.import_module('run_comparison')


def test_single_arm_never_admits_old_control(modules):
    _, bird = modules
    assert bird.pending_arms('x', {}, {}, 1, arms=('current',)) == ['current']
    records = {('current', 'x'): {'record': {'error_class': None}}}
    assert bird.pending_arms('x', records, {}, 1, arms=('current',)) == []


def test_infra_retry_remains_finite(modules):
    _, bird = modules
    records = {('current', 'x'): {'record': {'error_class': 'infra_failure'}}}
    assert bird.pending_arms('x', records, {('current', 'x'): 1}, 1, arms=('current',)) == ['current']
    assert bird.pending_arms('x', records, {('current', 'x'): 2}, 1, arms=('current',)) == []


@pytest.mark.parametrize('age,verified,stopped', [(400, True, False), (0, False, False), (0, True, True)])
def test_shared_quota_cannot_admit_on_stale_or_failed_snapshot(modules, tmp_path, age, verified, stopped):
    formal, _ = modules
    formal.write(formal.quota_file(tmp_path), {'verified': verified,
        'checked_utc': (datetime.now(timezone.utc) - timedelta(seconds=age)).isoformat(),
        'quota': {'total_available': 100000000}})
    if stopped:
        formal.write(tmp_path / 'dispatch-stop.json', {'reason': 'budget'})
    with pytest.raises(RuntimeError):
        formal.cached_quota(tmp_path)


def test_shared_read_is_not_an_api_call(modules, tmp_path, monkeypatch):
    formal, _ = modules
    monkeypatch.setattr(formal.requests.sessions.Session, 'request', lambda *a, **k: pytest.fail('No network'))
    formal.write(formal.quota_file(tmp_path), {'verified': True, 'checked_utc': formal.now(),
        'quota': {'total_available': 60000000}})
    assert formal.bird_quota(tmp_path)['available_usd'] == 120
