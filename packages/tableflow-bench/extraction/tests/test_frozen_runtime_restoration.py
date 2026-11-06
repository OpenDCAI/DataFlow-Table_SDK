"""An isolated runtime reproduces hashes instead of weakening the lock."""

import importlib.util
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[4]
spec = importlib.util.spec_from_file_location('runtime_restoration_test', ROOT / 'experiments/restore_frozen_evaluation_runtime.py')
runtime = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runtime)


def test_existing_file_is_copied_only_when_its_recorded_hash_matches(tmp_path, monkeypatch):
    (tmp_path / 'tool.py').write_bytes(b'original code\n')
    monkeypatch.setattr(runtime.subprocess, 'check_output', lambda *a, **k: pytest.fail('No Git fallback needed'))
    body, source = runtime.matching_bytes('tool.py', runtime.digest(b'original code\n'), repo=tmp_path)
    assert body == b'original code\n' and source == 'existing_recorded_hash'


def test_changed_worktree_uses_immutable_content_not_a_new_expected_hash(tmp_path, monkeypatch):
    (tmp_path / 'tool.py').write_bytes(b'new development code\n')
    monkeypatch.setattr(runtime.subprocess, 'check_output', lambda *a, **k: b'old code\n')
    expected = runtime.digest(b'old code\r\n')
    body, source = runtime.matching_bytes('tool.py', expected, repo=tmp_path)
    assert runtime.digest(body) == expected and body == b'old code\r\n'
    assert 'verified_line_endings' in source
    assert (tmp_path / 'tool.py').read_bytes() == b'new development code\n'


def test_unknown_content_cannot_be_accepted_by_updating_the_lock(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime.subprocess, 'check_output', lambda *a, **k: b'wrong code\n')
    with pytest.raises(ValueError, match='recorded runtime hash'):
        runtime.matching_bytes('tool.py', runtime.digest(b'expected code\n'), repo=tmp_path)


@pytest.mark.parametrize('relative', ['../outside.py', '.git/config', 'config.local.py', '.env',
                                    'Config.Local.py', '.GIT/config'])
def test_secret_or_escape_paths_are_never_materialized(tmp_path, relative):
    with pytest.raises(ValueError):
        runtime.safe_path(tmp_path, relative)


def test_existing_destination_cannot_be_overwritten(tmp_path):
    with pytest.raises(ValueError, match='fresh sibling directory'):
        runtime.restore(tmp_path / 'not-read', tmp_path)


def test_code_checkout_includes_manifest_and_offline_gates_but_not_datasets():
    assert 'packages/tableflow-bench/extraction/manifests' in runtime.CODE_PATHS
    assert 'packages/tableflow-bench/extraction/tests' in runtime.CODE_PATHS
    assert all(name not in runtime.CODE_PATHS for name in ('runs', 'external', '.venv-spider-dbt'))
    assert all(not name.endswith('/data') for name in runtime.CODE_PATHS)
