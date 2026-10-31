import json
from types import SimpleNamespace

import duckdb
import pytest

import profile_fresh_failures as diagnostic


def test_recursive_candidate_view_is_a_real_delivery_error_not_an_unknown_diagnostic(tmp_path, monkeypatch):
    source = tmp_path / 'run'
    trial = source / 'trial'
    submission = trial / 'submission/sample'
    submission.mkdir(parents=True)
    candidate = submission / 'candidate.duckdb'
    with duckdb.connect(str(candidate)) as db:
        db.execute('create table raw_data as select 1 as id')
        db.execute('create view output as select * from raw_data')
        db.execute('create or replace view output as select * from output')
    public = tmp_path / 'public'
    reference = public / 'evaluation_suite/gold/sample/reference.duckdb'
    reference.parent.mkdir(parents=True)
    with duckdb.connect(str(reference)) as db:
        db.execute('create table output as select 1 as id')
    metadata = public / 'evaluation_suite/gold/spider2_eval.jsonl'
    metadata.write_text(json.dumps({'instance_id': 'sample', 'evaluation': {'parameters': {
        'gold': reference.name, 'condition_tabs': ['output'], 'condition_cols': [[]], 'ignore_orders': [True]}}}))
    (trial / 'submission/results_metadata.jsonl').write_text(json.dumps({
        'instance_id': 'sample', 'answer_or_path': candidate.name}))
    monkeypatch.setattr(diagnostic, 'SOURCE', source / 'fresh_report.json')
    monkeypatch.setattr(diagnostic, 'PUBLIC', public)
    def forbidden_comparison(*args, **kwargs):
        raise AssertionError('An unreadable output cannot reach value comparison.')
    monkeypatch.setattr(diagnostic, '_load_matcher', lambda *_: SimpleNamespace(
        __globals__={'compare_pandas_table': forbidden_comparison}))
    report = diagnostic.profile({'task_id': 'sample', 'trial_directory': str(trial),
                                 'success': 0, 'submission_count': 1})
    assert report['classification'] == 'invalid_candidate_relation'
    assert report['variants'][0]['tables'][0]['error_type'] == 'BinderException'


def prepare_bounded_profile(tmp_path, monkeypatch, actual_rows, expected_rows):
    source = tmp_path / 'run'
    trial = source / 'trial'
    submission = trial / 'submission/sample'
    submission.mkdir(parents=True)
    candidate = submission / 'candidate.duckdb'
    with duckdb.connect(str(candidate)) as db:
        db.execute(f'create table output as select range as id from range({actual_rows})')
    public = tmp_path / 'public'
    reference = public / 'evaluation_suite/gold/sample/reference.duckdb'
    reference.parent.mkdir(parents=True)
    with duckdb.connect(str(reference)) as db:
        db.execute(f'create table output as select range as id from range({expected_rows})')
    (public / 'evaluation_suite/gold/spider2_eval.jsonl').write_text(json.dumps({
        'instance_id': 'sample', 'evaluation': {'parameters': {'gold': reference.name,
        'condition_tabs': ['output'], 'condition_cols': [[]], 'ignore_orders': [True]}}}))
    (trial / 'submission/results_metadata.jsonl').write_text(json.dumps({
        'instance_id': 'sample', 'answer_or_path': candidate.name}))
    monkeypatch.setattr(diagnostic, 'SOURCE', source / 'fresh_report.json')
    monkeypatch.setattr(diagnostic, 'PUBLIC', public)
    def forbidden(*args, **kwargs):
        raise AssertionError('Bounded shape checks must not reach value comparison.')
    monkeypatch.setattr(diagnostic, '_load_matcher', lambda *_: SimpleNamespace(
        __globals__={'compare_pandas_table': forbidden}))
    return {'task_id': 'sample', 'trial_directory': str(trial), 'success': 0, 'submission_count': 1}


def test_different_population_is_proven_without_fetching_large_frames(tmp_path, monkeypatch):
    row = prepare_bounded_profile(tmp_path, monkeypatch, 3, 2)
    result = diagnostic.profile(row, allowed_root=tmp_path, max_rows=1)
    assert result['classification'] == 'population_or_grain_mismatch'
    assert result['variants'][0]['tables'][0]['candidate_rows'] == 3
    assert result['variants'][0]['tables'][0]['reference_rows'] == 2


def test_row_limit_retains_uncertainty_instead_of_fabricating_a_new_score(tmp_path, monkeypatch):
    row = prepare_bounded_profile(tmp_path, monkeypatch, 3, 3)
    result = diagnostic.profile(row, max_rows=1)
    assert result['classification'] == 'diagnostic_limit_unverified'
    assert result['variants'][0]['matches'] is None
    assert result['original_success'] == 0


def test_opt_in_scope_does_not_weaken_original_path_guard(tmp_path, monkeypatch):
    row = prepare_bounded_profile(tmp_path, monkeypatch, 1, 1)
    monkeypatch.setattr(diagnostic, 'SOURCE', tmp_path / 'other_run/fresh_report.json')
    with pytest.raises(ValueError, match='historical trial'):
        diagnostic.profile(row)
    for value in (0, -1, False):
        with pytest.raises(ValueError, match='row limit'):
            diagnostic.profile(row, allowed_root=tmp_path, max_rows=value)
