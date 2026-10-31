import importlib.util
from pathlib import Path

import pytest

from run_portfolio_selection import digest, write

SPEC = importlib.util.spec_from_file_location('provided_completion_test', Path(__file__).with_name('run_provided_completion.py'))
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


@pytest.fixture
def prepared(tmp_path, monkeypatch):
    monkeypatch.setattr(MODULE, 'ROOT', tmp_path)
    source = tmp_path / 'external/spider2-upstream/spider2-dbt/examples/sample/sample.duckdb'
    source.parent.mkdir(parents=True)
    source.write_bytes(b'original immutable bytes')
    proof = tmp_path / 'runs/eligibility'
    proof.mkdir(parents=True)
    audit = proof / 'audit.py'
    audit.write_text('public-only selector')
    write(proof / 'eligibility_manifest.json', {'denominator': 62, 'labels_read_for_eligibility': False,
        'audit_sha256': digest(audit), 'tasks': [{'task_id': 'sample', 'eligible': True,
            'source': {'path': str(source.relative_to(tmp_path)), 'sha256': digest(source)},
            'public_file_hashes': {}, 'missing_models': [{'name': 'report'}]}]})
    return proof, tmp_path / 'runs/output', source


def test_preparation_preserves_source_and_uses_exact_binary_copy(prepared):
    proof, output, source = prepared
    manifest = MODULE.prepare(proof, output)
    assert manifest['model_calls'] == 0
    assert digest(output / 'submission/sample/sample.duckdb') == digest(source)
    assert manifest['source_labels_read_for_selection'] is False


def test_changed_source_is_refused_before_scoring(prepared):
    proof, output, source = prepared
    source.write_bytes(b'different')
    with pytest.raises(ValueError, match='Starting database changed'):
        MODULE.prepare(proof, output)


def test_scorer_errors_are_unknown_not_task_failure(prepared, monkeypatch):
    proof, output, _ = prepared
    manifest = MODULE.prepare(proof, output)
    monkeypatch.setattr(MODULE, 'score_submission_isolated', lambda **kwargs: {
        'rows': [{'instance_id': 'sample', 'score': 0, 'error': 'matcher_timeout:180s'}]})
    result = MODULE.finish(output, manifest, 180)
    assert result['unknown'] == 1 and result['incorrect'] == result['correct'] == 0


def test_mutated_candidate_is_not_credited(prepared, monkeypatch):
    proof, output, _ = prepared
    manifest = MODULE.prepare(proof, output)
    def scorer(**kwargs):
        (output / 'submission/sample/sample.duckdb').write_bytes(b'mutated')
        return {'rows': [{'instance_id': 'sample', 'score': 1, 'error': None}]}
    monkeypatch.setattr(MODULE, 'score_submission_isolated', scorer)
    result = MODULE.finish(output, manifest, 180)
    assert result['unknown'] == 1 and result['correct'] == 0


def test_output_is_never_silently_overwritten(prepared):
    proof, output, _ = prepared
    MODULE.prepare(proof, output)
    with pytest.raises(ValueError, match='fresh'):
        MODULE.prepare(proof, output)


def test_changed_submission_metadata_prevents_scoring(prepared, monkeypatch):
    proof, output, _ = prepared
    manifest = MODULE.prepare(proof, output)
    (output / 'submission/results_metadata.jsonl').write_text('')
    def fail(**kwargs):
        raise AssertionError('No scoring after metadata changed')
    monkeypatch.setattr(MODULE, 'score_submission_isolated', fail)
    with pytest.raises(ValueError, match='metadata changed'):
        MODULE.finish(output, manifest, 180)


@pytest.mark.parametrize('rows', [[], [{'instance_id': 'other', 'score': 1, 'error': None}],
    [{'instance_id': 'sample', 'score': 1, 'error': None}] * 2])
def test_incomplete_or_duplicate_scoring_ids_are_not_published(prepared, monkeypatch, rows):
    proof, output, _ = prepared
    manifest = MODULE.prepare(proof, output)
    monkeypatch.setattr(MODULE, 'score_submission_isolated', lambda **kwargs: {'rows': rows})
    with pytest.raises(ValueError, match='identities'):
        MODULE.finish(output, manifest, 180)
    assert not (output / 'report.json').exists()
