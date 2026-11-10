"""Fixed baseline reuse must preserve wrong/invalid outcomes, never best-of select."""

import importlib
import json
from pathlib import Path

import pytest


@pytest.fixture
def runner(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[4] / 'experiments'))
    return importlib.import_module('run_repair_gap_iteration')


def setup_pair(tmp_path):
    previous, output = tmp_path / 'previous', tmp_path / 'next'
    jobs = [{'id': 'a', 'task': 'a', 'variant': 'control'}, {'id': 'b', 'task': 'b', 'variant': 'control'}]
    for root, state in ((previous, 'stopped'), (output, 'prepared')):
        (root / 'control_r1').mkdir(parents=True)
        for name, data in [('manifest.json', {'model': 'same', 'jobs': jobs}),
                           ('control_r1/manifest.json', {'source_sha256': {}, 'jobs': jobs, 'light_data_sha256': {}}),
                           ('progress.json', {'state': state})]:
            (root / name).write_text(json.dumps(data), encoding='utf-8')
    (previous / 'finished.json').write_text(json.dumps([
        {**jobs[0], 'valid': True, 'correct': False}, {**jobs[1], 'valid': False, 'correct': False}]), encoding='utf-8')
    return previous, output


def test_wrong_and_invalid_controls_are_preserved(runner, tmp_path):
    previous, output = setup_pair(tmp_path)
    runner.reuse_fixed_control(output, previous)
    rows = runner.read(output / 'finished.json')
    assert len(rows) == 2 and not any(row['correct'] for row in rows)
    assert rows[1]['valid'] is False
    assert all(row['reused_fixed_control'] for row in rows)
    assert runner.paths(output, rows[0])[0] == previous / 'control_r1'


@pytest.mark.parametrize('field', ['model', 'light_comparison_mode'])
def test_protocol_change_refuses_reuse(runner, tmp_path, field):
    previous, output = setup_pair(tmp_path)
    plan = runner.read(output / 'manifest.json')
    plan[field] = 'changed'
    runner.write(output / 'manifest.json', plan)
    with pytest.raises(ValueError, match='protocols differ'):
        runner.reuse_fixed_control(output, previous)


def test_data_change_refuses_reuse(runner, tmp_path):
    previous, output = setup_pair(tmp_path)
    manifest = runner.read(output / 'control_r1/manifest.json')
    manifest['light_data_sha256'] = {'data': 'changed'}
    runner.write(output / 'control_r1/manifest.json', manifest)
    with pytest.raises(ValueError, match='cohort differs'):
        runner.reuse_fixed_control(output, previous)
