import json
from pathlib import Path

import pytest

import replay_provided_policy as replay


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding='utf-8')


@pytest.fixture
def fixture(tmp_path, monkeypatch):
    monkeypatch.setattr(replay, 'ROOT', tmp_path)
    # Runtime fingerprinting must still reference this real experiment source.
    selection = tmp_path / 'runs/selection'
    selection.mkdir(parents=True)
    (selection / 'audit.py').write_text('public-only rule')
    tasks, formal_rows = [], []
    for index in range(62):
        identity = f'task{index}'
        source = tmp_path / 'external/spider2-upstream/spider2-dbt/examples' / identity / 'data.duckdb'
        source.parent.mkdir(parents=True)
        source.write_bytes(b'official input')
        tasks.append({'task_id': identity, 'eligible': index < 6,
            'source': {'path': str(source.relative_to(tmp_path)), 'sha256': replay.digest(source)},
            'public_file_hashes': {}})
        trial = tmp_path / 'runs/formal' / identity / 'trial'
        submitted = index != 61
        if submitted:
            metadata = trial / 'submission/results_metadata.jsonl'
            save(metadata, {'instance_id': identity, 'answer_type': 'file', 'answer_or_path': 'answer.duckdb'})
            candidate = metadata.parent / identity / 'answer.duckdb'
            candidate.parent.mkdir()
            candidate.write_bytes(b'model output')
        else:
            save(trial / 'summary.json', {'record': {'error_class': 'agent_failure'}})
        formal_rows.append({'task_id': identity, 'profile': 'enhanced', 'trial_directory': str(trial),
            'submission_count': int(submitted), 'success': int(index % 2 == 0),
            'source_provenance_verified': True, 'model_requests': 20})
    formal = tmp_path / 'runs/formal/report.json'
    save(formal, {'rows': formal_rows})
    save(selection / 'eligibility_manifest.json', {'labels_read_for_eligibility': False,
        'denominator': 62, 'cohort': str(formal.relative_to(tmp_path)), 'cohort_sha256': replay.digest(formal),
        'audit_sha256': replay.digest(selection / 'audit.py'), 'policy': 'public coverage only', 'tasks': tasks})
    upstream = tmp_path / 'external/spider2-upstream/spider2-dbt/evaluation_suite'
    save(upstream / 'gold/spider2_eval.jsonl', {'instance_id': 'unused', 'evaluation': {}})
    (upstream / 'eval_utils.py').write_text('# official matcher fixture')
    wrapper = tmp_path / 'packages/tableflow-bench/extraction/src/extraction/spider2_dbt/score.py'
    wrapper.parent.mkdir(parents=True)
    wrapper.write_text('# wrapper fixture')
    return selection, tmp_path / 'runs/output', formal


def test_complete_fixed_policy_has_six_provided_and_one_unsubmitted(fixture):
    selection, output, _ = fixture
    plan = replay.prepare(selection, output)
    assert len(plan['jobs']) == 62
    assert sum(row['route'] == 'provided_input_database_reuse' for row in plan['jobs']) == 6
    assert sum(row['state'] == 'unsubmitted' for row in plan['jobs']) == 1
    assert plan['selection_uses_scores'] is False and plan['model_calls'] == 0
    assert plan['kind'] == 'cached_output_policy_replay_not_fresh_model_run'


def test_flipping_archived_scores_does_not_change_routes(fixture):
    selection, output, formal = fixture
    first = replay.prepare(selection, output)
    data = replay.read(formal)
    for row in data['rows']:
        row['success'] = 1 - row['success']
    save(formal, data)
    frozen = replay.read(selection / 'eligibility_manifest.json')
    frozen['cohort_sha256'] = replay.digest(formal)
    save(selection / 'eligibility_manifest.json', frozen)
    second = replay.prepare(selection, output.with_name('second'))
    assert [(row['task_id'], row['route']) for row in first['jobs']] == [
        (row['task_id'], row['route']) for row in second['jobs']]


def test_missing_recorded_candidate_is_not_silently_zero(fixture):
    selection, output, formal = fixture
    row = replay.read(formal)['rows'][10]
    (Path(row['trial_directory']) / 'submission/task10/answer.duckdb').unlink()
    with pytest.raises(ValueError, match='candidate is missing'):
        replay.prepare(selection, output)


def test_missing_metadata_is_not_silently_an_agent_non_submission(fixture):
    selection, output, formal = fixture
    row = replay.read(formal)['rows'][10]
    (Path(row['trial_directory']) / 'submission/results_metadata.jsonl').unlink()
    with pytest.raises(ValueError, match='delivery count'):
        replay.prepare(selection, output)


def test_changed_public_source_prevents_replay(fixture):
    selection, output, _ = fixture
    data = replay.read(selection / 'eligibility_manifest.json')
    (replay.ROOT / data['tasks'][0]['source']['path']).write_bytes(b'changed')
    with pytest.raises(ValueError, match='starting input changed'):
        replay.prepare(selection, output)


def test_output_is_fresh_only(fixture):
    selection, output, _ = fixture
    replay.prepare(selection, output)
    with pytest.raises(ValueError, match='Fresh output'):
        replay.prepare(selection, output)


@pytest.mark.parametrize('kind', ['infra_failure', None, 'unknown'])
def test_unsubmitted_infrastructure_or_unknown_records_are_not_zero(fixture, kind):
    selection, output, formal = fixture
    row = replay.read(formal)['rows'][61]
    save(Path(row['trial_directory']) / 'summary.json', {'record': {'error_class': kind}})
    with pytest.raises(ValueError, match='not a verified agent failure'):
        replay.prepare(selection, output)


def test_scorer_wrapper_is_pinned_and_cost_is_incremental(fixture):
    selection, output, _ = fixture
    plan = replay.prepare(selection, output)
    wrapper = replay.ROOT / 'packages/tableflow-bench/extraction/src/extraction/spider2_dbt/score.py'
    assert str(wrapper) in plan['input_hashes']
    assert plan['historical_model_generation_cost_included'] is False


def test_submission_directory_link_cannot_escape_trial(fixture, tmp_path):
    selection, output, formal = fixture
    row = replay.read(formal)['rows'][10]
    trial = Path(row['trial_directory'])
    submission = trial / 'submission'
    outside = tmp_path / 'outside'
    submission.rename(outside)
    try:
        submission.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip('Directory symlinks are not available without Windows privileges.')
    with pytest.raises(ValueError, match='escapes'):
        replay.prepare(selection, output)
