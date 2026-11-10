import importlib.util
import json
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT / 'experiments'))
spec = importlib.util.spec_from_file_location('latest_repeats', ROOT / 'experiments/run_latest_our_claude_repeats.py')
repeat = importlib.util.module_from_spec(spec)
spec.loader.exec_module(repeat)


def states(root, valid=300, jobs=67, spider_state='completed', circuit=None):
    for name, value in {
        'bird': {'state': 'completed', 'arms': {'current': {'valid': valid}}},
        'spider': {'state': spider_state, 'jobs': [
            {'state': 'completed' if i % 2 else 'preflight_blocked'} for i in range(jobs)],
            'circuit_breaker': circuit or []},
    }.items():
        path = root / name / 'progress.json'
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(value), encoding='utf-8')


def test_complete_scan_can_advance_without_hiding_reference_blocks(tmp_path):
    states(tmp_path)
    assert repeat.round_finished(tmp_path)


@pytest.mark.parametrize('options', [
    {'valid': 299}, {'jobs': 66}, {'spider_state': 'circuit_stopped'},
    {'circuit': [{'reason': 'auth_failure'}]},
])
def test_partial_or_stopped_scan_cannot_advance(tmp_path, options):
    states(tmp_path, **options)
    assert not repeat.round_finished(tmp_path)


def test_fingerprint_changes_with_source_not_line_endings(tmp_path):
    file = tmp_path / 'module.py'
    file.write_bytes(b'x = 1\r\n')
    before = repeat.source_fingerprint(tmp_path)
    file.write_bytes(b'x = 1\n')
    assert repeat.source_fingerprint(tmp_path) == before
    file.write_bytes(b'x = 2\n')
    assert repeat.source_fingerprint(tmp_path) != before


def test_existing_replicate_never_overwritten(tmp_path):
    (tmp_path / 'campaign.json').write_text('{}', encoding='utf-8')
    (tmp_path / 'replicate-02').mkdir()
    with pytest.raises(ValueError, match='overwrite'):
        repeat.prepare_round(tmp_path, 2)
