"""The fixed-cohort report must not turn partial runs or drift into success."""

import hashlib
import importlib.util
import json
from pathlib import Path

import pytest


def setup(tmp_path, monkeypatch, correct=21):
    root = Path(__file__).resolve().parents[4]
    spec = importlib.util.spec_from_file_location('frozen_cohort_report', root / 'experiments/spider33/run_cohort.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, 'ROOT', tmp_path)
    tasks = ['task' + str(index) for index in range(62)]
    prior = tmp_path / 'runs/spider_generalization_20261021_teacher/formal_combined_report.json'
    prior.parent.mkdir(parents=True)
    prior.write_text(json.dumps({'rows': [{'task_id': task, 'profile': 'enhanced'} for task in tasks]}))
    runtime = tmp_path / 'runtime.py'
    runtime.write_text('frozen_runtime')
    output = tmp_path / 'run'
    output.mkdir()
    hashes = {'tableflow/extraction/entry.py': 'fixed_source'}
    (output / 'experiment_manifest.json').write_text(json.dumps({'task_ids': tasks, 'source_hashes': hashes,
        'runtime_hashes': {'runtime.py': hashlib.sha256(runtime.read_bytes()).hexdigest()}}))
    for index, task in enumerate(tasks):
        trial = output / 'cohort' / (task + '__enhanced') / 'trial'
        trial.mkdir(parents=True)
        (trial / 'summary.json').write_text(json.dumps({'task_id': task, 'record': {
            'metadata': {'module_source_hashes': hashes}, 'elapsed_seconds': 10, 'error_class': None},
            'score': {'correct': int(index < correct), 'submitted': 1, 'rows': [{'error': None}]},
            'module_calls': 1, 'request_budget': {'used': 20}, 'usage': {}}))
    (output / 'cohort/progress.json').write_text('{"state":"completed","workers_active":0}')
    return module, output, runtime


def test_complete_21_of_62_is_verified_but_20_is_not(tmp_path, monkeypatch):
    module, output, _ = setup(tmp_path, monkeypatch, correct=20)
    assert not module.report(output)['target_verified']
    file = output / 'cohort/task20__enhanced/trial/summary.json'
    row = json.loads(file.read_text())
    row['score']['correct'] = 1
    file.write_text(json.dumps(row))
    assert module.report(output)['target_verified']


def test_partial_runtime_drift_or_budget_overrun_never_passes(tmp_path, monkeypatch):
    module, output, runtime = setup(tmp_path, monkeypatch)
    progress = output / 'cohort/progress.json'
    progress.write_text('{"state":"running","workers_active":1}')
    assert not module.report(output)['target_verified']
    progress.write_text('{"state":"completed","workers_active":0}')
    runtime.write_text('changed_runtime')
    assert not module.report(output)['target_verified']


def test_runtime_provenance_or_request_overrun_blocks_completion(tmp_path, monkeypatch):
    module, output, _ = setup(tmp_path, monkeypatch)
    file = output / 'cohort/task0__enhanced/trial/summary.json'
    row = json.loads(file.read_text())
    row['request_budget']['used'] = 21
    file.write_text(json.dumps(row))
    assert not module.report(output)['target_verified']
    row['request_budget']['used'] = 20
    row['record']['metadata']['module_source_hashes'] = {}
    file.write_text(json.dumps(row))
    assert not module.report(output)['complete']


def test_replacing_an_unfinished_task_is_not_a_valid_cohort(tmp_path, monkeypatch):
    module, output, _ = setup(tmp_path, monkeypatch)
    file = output / 'experiment_manifest.json'
    row = json.loads(file.read_text())
    row['task_ids'][-1] = 'easier_replacement'
    file.write_text(json.dumps(row))
    with pytest.raises(ValueError, match='predeclared'):
        module.report(output)
