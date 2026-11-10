import hashlib
import importlib.util
import json
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[4]
SPEC = importlib.util.spec_from_file_location('bird_comparison_prepare', ROOT / 'experiments/bird_interact/prepare_comparison.py')
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


def fixture(tmp_path):
    tasks = [{'instance_id': f'task_{i}', 'selected_database': 'db', 'amb_user_query': f'Question {i}',
              'follow_up': {'query': 'Next question'}} for i in range(300)]
    path = tmp_path / 'public.jsonl'
    path.write_text(''.join(json.dumps(row) + '\n' for row in tasks), encoding='utf-8')
    manifest = {'mode': 'a-interact', 'task_ids': [row['instance_id'] for row in tasks],
                'dataset_sha256': hashlib.sha256(path.read_bytes()).hexdigest()}
    return tasks, path, manifest


def test_exact_300_public_manifest(tmp_path):
    tasks, path, manifest = fixture(tmp_path)
    assert len(MODULE.validate_public(manifest, path)) == 300


def test_reject_hash_relock(tmp_path):
    _, path, manifest = fixture(tmp_path)
    manifest['dataset_sha256'] = 'bad'
    with pytest.raises(ValueError, match='bytes differ'):
        MODULE.validate_public(manifest, path)


def test_reject_duplicate_ids(tmp_path):
    tasks, path, manifest = fixture(tmp_path)
    tasks[-1] = tasks[0]
    path.write_text(''.join(json.dumps(row) + '\n' for row in tasks), encoding='utf-8')
    with pytest.raises(ValueError, match='unique'):
        MODULE.validate_public(manifest, path)


def test_missing_gt_is_not_ready(tmp_path):
    _, path, manifest = fixture(tmp_path)
    public = MODULE.validate_public(manifest, path)
    assert not MODULE.validate_scoring(public, None)['ready']
    assert MODULE.validate_scoring(public, path)['valid_tasks'] == 0


def test_reject_changed_public_objective(tmp_path):
    tasks, path, manifest = fixture(tmp_path)
    public = MODULE.validate_public(manifest, path)
    tasks[0]['amb_user_query'] = 'Different question'
    scoring = tmp_path / 'scoring.jsonl'
    scoring.write_text(''.join(json.dumps(row) + '\n' for row in tasks), encoding='utf-8')
    with pytest.raises(ValueError, match='public task field'):
        MODULE.validate_scoring(public, scoring)


def test_complete_scoring_data(tmp_path):
    tasks, path, manifest = fixture(tmp_path)
    public = MODULE.validate_public(manifest, path)
    for task in tasks:
        task.update(sol_sql='SELECT 1', test_cases=['example offline test'])
        task['follow_up'].update(sol_sql='SELECT 2', test_cases=['follow-up offline test'])
    scoring = tmp_path / 'scoring.jsonl'
    scoring.write_text(''.join(json.dumps(row) + '\n' for row in tasks), encoding='utf-8')
    assert MODULE.validate_scoring(public, scoring)['valid_tasks'] == 300
    assert MODULE.validate_scoring(public, scoring)['ready']


def test_query_can_use_official_default_comparator_without_custom_test_code(tmp_path):
    tasks, path, manifest = fixture(tmp_path)
    public = MODULE.validate_public(manifest, path)
    for task in tasks:
        task.update(category='Query', sol_sql='SELECT 1', test_cases=[])
        task['follow_up'].update(sol_sql='SELECT 2', test_cases=[])
    scoring = tmp_path / 'scoring.jsonl'
    scoring.write_text(''.join(json.dumps(row) + '\n' for row in tasks), encoding='utf-8')
    assert MODULE.validate_scoring(public, scoring)['ready']


def test_write_task_requires_custom_tests(tmp_path):
    tasks, path, manifest = fixture(tmp_path)
    public = MODULE.validate_public(manifest, path)
    for task in tasks:
        task.update(category='Management', sol_sql='CREATE TABLE t (id INT)', test_cases=[])
        task['follow_up'].update(sol_sql='SELECT 2', test_cases=[])
    scoring = tmp_path / 'scoring.jsonl'
    scoring.write_text(''.join(json.dumps(row) + '\n' for row in tasks), encoding='utf-8')
    assert MODULE.validate_scoring(public, scoring)['valid_tasks'] == 0
