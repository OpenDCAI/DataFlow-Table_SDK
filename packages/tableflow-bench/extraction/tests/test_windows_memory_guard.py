import json
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[4]
GUARD = ROOT / 'experiments/windows_memory_guard.py'
pytestmark = pytest.mark.skipif(sys.platform != 'win32', reason='Windows Job Objects')


def guarded(tmp_path, code, limit=128):
    result = tmp_path / 'guard.json'
    child = subprocess.run([sys.executable, str(GUARD), '--result', str(result),
        '--limit-mib', str(limit), '--', sys.executable, '-c', code],
        cwd=ROOT, capture_output=True, text=True, timeout=30)
    return child, json.loads(result.read_text(encoding='utf-8'))


def test_normal_child_runs_and_preserves_output(tmp_path):
    child, report = guarded(tmp_path, 'print("guard-ok")')
    assert child.returncode == 0, child.stderr
    assert 'guard-ok' in child.stdout
    assert report['assigned_before_execution']
    assert report['model_calls_by_guard'] == 0


def test_large_allocation_is_bounded_without_exhausting_host(tmp_path):
    child, report = guarded(tmp_path, 'x=bytearray(256*1024*1024)')
    assert child.returncode != 0
    assert report['assigned_before_execution']
    assert report['enforced_memory_limit_bytes'] == 128 * 1024 ** 2
    assert report['enforced_limit_flags'] & 0x200
    assert report['memory_limit_notification_received']
    assert report['status'] == 'resource_limit'
    assert child.returncode == 88


def test_descendant_cannot_escape_job_memory_limit(tmp_path):
    code = 'import subprocess,sys;sys.exit(subprocess.call([sys.executable,"-c","x=bytearray(256*1024*1024)"]))'
    child, report = guarded(tmp_path, code)
    assert child.returncode != 0
    assert report['scope'] == 'entire_process_tree'
    assert report['enforced_memory_limit_bytes'] == 128 * 1024 ** 2
    assert report['memory_limit_notification_received']
    assert child.returncode == 88
