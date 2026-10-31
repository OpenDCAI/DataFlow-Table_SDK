import json

import pytest

import audit_captured_dependency_completeness as audit


def capture(tmp_path, monkeypatch):
    monkeypatch.setattr(audit.prep, 'ROOT', tmp_path)
    path = tmp_path / 'runs/sample/summary.json'
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({'task_id': 'sample', 'score': {'correct': 0}}))
    return path, {'task_id': 'sample', 'summary_path': 'runs/sample/summary.json',
                  'summary_sha256': audit.prep.digest(path), 'score': None,
                  'state': 'budget_stopped_unscored'}


def test_context_capture_does_not_reclassify_budget_stop_as_wrong(tmp_path, monkeypatch):
    path, job = capture(tmp_path, monkeypatch)
    selected, summary = audit.verified_capture(job)
    assert selected == path and summary['score']['correct'] == 0
    assert job['score'] is None and job['state'] == 'budget_stopped_unscored'


@pytest.mark.parametrize('fault', ['identity', 'hash', 'outside'])
def test_context_capture_requires_immutable_owned_identity(tmp_path, monkeypatch, fault):
    path, job = capture(tmp_path, monkeypatch)
    if fault == 'identity':
        job['task_id'] = 'other'
    elif fault == 'hash':
        path.write_text('{}')
    else:
        job['summary_path'] = '../outside/summary.json'
    with pytest.raises(ValueError):
        audit.verified_capture(job)


def test_direct_budget_keeps_full_definitions_without_expanding_children():
    definitions = [{'name': 'direct', 'sql': 'select id from child', 'dependencies': ['child']}]
    result = audit.direct_budget_observation(definitions)
    assert result['complete_definition_names'] == ['direct']
    assert not result['omitted_or_identity_only_names']
    assert result['ancestors_not_expanded'] and not result['live_generation_modified']
    assert result['selected_list_characters'] <= result['selected_list_budget']


def test_direct_budget_does_not_present_an_oversized_sql_preview_as_complete():
    result = audit.direct_budget_observation([{'name': 'large', 'sql': 'select 1 ' * 3000}])
    assert not result['complete_definition_names']
    assert result['omitted_or_identity_only_names'] == ['large']
    assert result['selected_list_characters'] <= 16384
