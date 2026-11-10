"""Review exports retain outcomes without raw task data or credentials."""

import hashlib
import importlib.util
import json
from pathlib import Path
import sys

import pytest


SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'
sys.path.insert(0, str(SCRIPTS))
spec = importlib.util.spec_from_file_location('review_export', SCRIPTS / 'export_extraction_review.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def fixture(tmp_path, monkeypatch):
    source = tmp_path / 'src'
    code = source / 'tableflow/extraction/__init__.py'
    code.parent.mkdir(parents=True)
    code.write_bytes(b'# frozen\n')
    run = tmp_path / 'enhanced'
    run.mkdir()
    config = {'model': 'test', 'api_key': 'DO-NOT-EXPORT', 'sources': {
        'src\\tableflow\\extraction\\__init__.py': hashlib.sha256(code.read_bytes()).hexdigest(),
    }}
    (run / 'run_config.json').write_text(json.dumps(config), encoding='utf-8')
    (run / 'error_audit.json').write_text(json.dumps({
        'tasks': 1, 'recorded_correct': 1, 'stored_score_reproduced': True,
        'all_sql_results_reproduced': True, 'all_replayed_scores_reproduced': True,
        'cases': [{'secret': 'DO-NOT-EXPORT'}],
    }), encoding='utf-8')
    (run / 'local_guard_audit.json').write_text(json.dumps({
        'model_calls': 0, 'tasks_with_local_edits': 0, 'rescued': [],
        'regressed': [], 'scope': 'diagnostic', 'cases': ['DO-NOT-EXPORT'],
    }), encoding='utf-8')

    def describe(path):
        metrics = {key: 0 for key in module.METRICS}
        metrics.update(complete=True, planned=1, completed=1)
        rows = {'task/l0': {'correct': path == run, 'execution_success': True,
                           'elapsed_seconds': 1, 'result_rows': ['DO-NOT-EXPORT']}}
        return metrics, rows

    monkeypatch.setattr(module, 'describe', describe)
    return tmp_path / 'control', run, source, code


def test_allowlisted_export(tmp_path, monkeypatch):
    control, run, source, _ = fixture(tmp_path, monkeypatch)
    result = module.export(control, run, source)
    assert result['paired_gains'] == 1
    assert result['paired_losses'] == 0
    assert 'DO-NOT-EXPORT' not in json.dumps(result)
    assert len(result['source_sha256']) == 1


def test_reject_changed_source(tmp_path, monkeypatch):
    control, run, source, code = fixture(tmp_path, monkeypatch)
    code.write_bytes(b'# different\n')
    with pytest.raises(ValueError, match='differs from evaluated snapshot'):
        module.export(control, run, source)


def test_reject_different_cohorts(tmp_path, monkeypatch):
    control, run, source, _ = fixture(tmp_path, monkeypatch)
    original = module.describe

    def different(path):
        metrics, rows = original(path)
        if path == control:
            rows = {'another/l0': rows.pop('task/l0')}
        return metrics, rows

    monkeypatch.setattr(module, 'describe', different)
    with pytest.raises(ValueError, match='cohorts differ'):
        module.export(control, run, source)
