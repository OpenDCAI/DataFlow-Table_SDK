import importlib.util
import json
from pathlib import Path

import pytest


@pytest.fixture
def queue():
    root = Path(__file__).resolve().parents[4]
    path = root / 'packages/tableflow-bench/extraction/scripts/run_spider2_module_paired.py'
    spec = importlib.util.spec_from_file_location('test_publication_queue', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_transient_reader_sharing_conflict_retries_only_replace(queue, monkeypatch, tmp_path):
    original = Path.replace
    attempts, sleeps = [], []
    def replace(source, destination):
        attempts.append(source)
        if len(attempts) <= 2:
            raise PermissionError('Reader has destination open')
        return original(source, destination)
    monkeypatch.setattr(Path, 'replace', replace)
    monkeypatch.setattr(queue.time, 'sleep', sleeps.append)
    path = tmp_path / 'progress.json'
    queue.write(path, {'completed': 7})
    assert json.loads(path.read_text()) == {'completed': 7}
    assert len(attempts) == 3 and sleeps == [.05, .05]
    assert not path.with_suffix('.json.tmp').exists()


def test_permanent_failure_is_bounded_and_preserves_previous_progress(queue, monkeypatch, tmp_path):
    sleeps = []
    path = tmp_path / 'progress.json'
    path.write_text('{"completed": 6}')
    def blocked(*args):
        raise PermissionError('Permanent ACL failure')
    monkeypatch.setattr(Path, 'replace', blocked)
    monkeypatch.setattr(queue.time, 'sleep', sleeps.append)
    with pytest.raises(PermissionError):
        queue.write(path, {'completed': 7})
    assert len(sleeps) == 39
    assert json.loads(path.read_text()) == {'completed': 6}
    assert json.loads(path.with_suffix('.json.tmp').read_text()) == {'completed': 7}


def test_unrelated_io_error_is_not_hidden(queue, monkeypatch, tmp_path):
    def disk_full(*args):
        raise OSError('Disk full')
    monkeypatch.setattr(Path, 'replace', disk_full)
    monkeypatch.setattr(queue.time, 'sleep', lambda _: pytest.fail('Must not retry arbitrary I/O errors'))
    with pytest.raises(OSError, match='Disk full'):
        queue.write(tmp_path / 'progress.json', {})
