"""Independent CLI diagnostics retain global and local admission guards."""

from datetime import datetime, timedelta, timezone
from pathlib import Path
import json
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[4] / 'experiments/bird_interact'))
import probe_cli_step_budget as probe


def test_deadline_comparison_has_identical_cap_but_explicit_wall_clock_difference():
    assert probe.policies() == {'legacy': {'decision_seconds': 90, 'task_seconds': 180},
                                'steps': {'decision_seconds': 600, 'task_seconds': None}}


def test_scoring_input_uses_utf8_independently_of_windows_locale(tmp_path):
    file = tmp_path / 'tasks.jsonl'
    task = {'instance_id': 'demo', 'amb_user_query': 'Use \u201cvalue\u201d.'}
    file.write_text(json.dumps(task, ensure_ascii=False) + '\n', encoding='utf-8')
    assert probe.scoring_task(file, 'demo') == task
    with pytest.raises(ValueError, match='absent'):
        probe.scoring_task(file, 'not-in-manifest')


def test_private_cli_home_exists_before_launch_and_preserves_static_cache(tmp_path):
    home = probe.cli_home(tmp_path)
    assert home.is_dir() and home.parent == tmp_path
    marker = home / 'static-cache-marker'
    marker.write_text('keep')
    assert probe.cli_home(tmp_path) == home and marker.read_text() == 'keep'


def test_pinned_codex_plugin_flags_use_the_registered_singular_feature_name():
    assert probe.CODEX_PLUGIN_FLAGS == ('--disable', 'plugins', '--disable', 'remote_plugin')


def context(monkeypatch):
    plan = {'opening_quota': {'total_used': 500000}, 'probe_observed_shared_stop_usd': 3}
    snapshot = {'verified': True, 'checked_utc': datetime.now(timezone.utc).isoformat(),
                'quota': {'total_used': 500100, 'total_available': 100000000}}
    monkeypatch.setattr(probe.common, 'campaign_spend', lambda plan, quota: 200)
    return plan, snapshot


def test_original_cumulative_stop_cannot_be_reset_by_new_diagnostic(monkeypatch):
    plan, snapshot = context(monkeypatch)
    monkeypatch.setattr(probe.common, 'campaign_spend', lambda plan, quota: 350)
    with pytest.raises(RuntimeError, match='cumulative budget'):
        probe.admitted(plan, snapshot)


def test_verified_fresh_quota_with_reserve_admits_only_within_local_window(monkeypatch):
    plan, snapshot = context(monkeypatch)
    probe.admitted(plan, snapshot)
    snapshot['quota']['total_used'] += 3 * 500000
    with pytest.raises(RuntimeError):
        probe.admitted(plan, snapshot)


@pytest.mark.parametrize('condition', ['unverified', 'stale', 'reserve'])
def test_unverified_stale_or_reserve_snapshot_blocks_before_model_request(monkeypatch, condition):
    plan, snapshot = context(monkeypatch)
    if condition == 'unverified':
        snapshot['verified'] = False
    elif condition == 'stale':
        snapshot['checked_utc'] = (datetime.now(timezone.utc) - timedelta(seconds=181)).isoformat()
    else:
        snapshot['quota']['total_available'] = 20 * 500000
    with pytest.raises(RuntimeError):
        probe.admitted(plan, snapshot)
