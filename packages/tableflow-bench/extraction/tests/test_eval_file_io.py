"""A monitor read lock cannot cancel healthy paid workers."""

import importlib.util
import json
from pathlib import Path

import pytest


@pytest.fixture
def writer(monkeypatch):
    path = Path(__file__).resolve().parents[4] / 'experiments/eval_file_io.py'
    spec = importlib.util.spec_from_file_location('eval_file_io_test', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module.time, 'sleep', lambda _: None)
    return module.write_json_atomic


def test_transient_windows_lock_retries_without_changing_results(writer, tmp_path, monkeypatch):
    original = Path.replace
    attempts = []
    def replace(path, destination):
        attempts.append(destination)
        if len(attempts) <= 3:
            raise PermissionError('simulated Windows reader lock')
        return original(path, destination)
    monkeypatch.setattr(Path, 'replace', replace)
    file = tmp_path / 'finished.json'
    assert writer(file, {'finished': 1})
    assert json.loads(file.read_text()) == {'finished': 1} and len(attempts) == 4
    assert not list(tmp_path.glob('*.tmp'))


def test_persistently_locked_monitor_skips_frame_not_run(writer, tmp_path, monkeypatch):
    def locked(*args):
        raise PermissionError('reader lock')
    monkeypatch.setattr(Path, 'replace', locked)
    assert writer(tmp_path / 'progress.json', {'active': 4}, attempts=2) is False
    assert not list(tmp_path.glob('*.tmp'))


def test_results_remain_mandatory_durable_writes(writer, tmp_path, monkeypatch):
    def locked(*args):
        raise PermissionError('reader lock')
    monkeypatch.setattr(Path, 'replace', locked)
    with pytest.raises(PermissionError):
        writer(tmp_path / 'finished.json', {'finished': 1}, attempts=2)
    assert not list(tmp_path.glob('*.tmp'))
