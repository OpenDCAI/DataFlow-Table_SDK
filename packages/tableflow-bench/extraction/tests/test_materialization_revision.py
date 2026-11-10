"""A changed database is not evidence that the latest SQL was materialized."""

import json
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
import duckdb

from tableflow_bench.extraction.spider2_dbt.runner import (
    OurDbtGenerator,
    _harness_finalize_candidate,
    _materialization_revision,
    _dbt_materialization_evidence,
    _snapshot,
    run_tasks,
)


RUNNER = 'tableflow_bench.extraction.spider2_dbt.runner'


def project(root):
    (root / 'models').mkdir(parents=True)
    (root / 'models/answer.sql').write_text('select 1 as answer', encoding='utf-8')
    (root / 'demo.duckdb').write_bytes(b'initial database')
    return _snapshot(root)


def checkpoint(root):
    (root / 'demo.duckdb').write_bytes(b'first materialization')
    return {**_materialization_revision(_snapshot(root)), 'coverage': 'full_project', 'dbt_options': []}


def test_successful_dbt_run_records_revision_without_prompting_with_hashes(tmp_path):
    project(tmp_path)
    generator = OurDbtGenerator(model='fake', api_base='http://offline.invalid', api_key='unused', dbt_executable='dbt')
    with patch(RUNNER + '.subprocess.run', return_value=Mock(returncode=0, stdout='ok', stderr='')):
        result = generator._run_dbt(tmp_path, {'command': 'run'})
    assert result['validation_success']
    proof = generator.runtime_metadata['dbt_materialization_checkpoint']
    assert proof['inputs'] == _materialization_revision(_snapshot(tmp_path))['inputs']
    assert proof['coverage'] == 'full_project'
    assert 'dbt_source_revision_v1' not in json.dumps(result)


@pytest.mark.parametrize('command', ['compile', 'test', 'parse'])
def test_non_materializing_commands_do_not_create_checkpoint(tmp_path, command):
    project(tmp_path)
    generator = OurDbtGenerator(model='fake', api_base='http://offline.invalid', api_key='unused', dbt_executable='dbt')
    with patch(RUNNER + '.subprocess.run', return_value=Mock(returncode=0, stdout='ok', stderr='')):
        generator._run_dbt(tmp_path, {'command': command})
    assert 'dbt_materialization_checkpoint' not in generator.runtime_metadata


def test_later_sql_edit_rebuilds_changed_model_and_descendants(tmp_path):
    before = project(tmp_path)
    proof = checkpoint(tmp_path)
    (tmp_path / 'models/answer.sql').write_text('select 2 as answer', encoding='utf-8')
    with patch(RUNNER + '.subprocess.run', return_value=Mock(returncode=0, stdout='ok', stderr='')) as run:
        _, result = _harness_finalize_candidate(tmp_path, before=before, dbt_executable='dbt',
                                               materialization_checkpoint=proof)
    assert result['success']
    assert result['stale_recorded_materialization']
    assert result['selection'] == ['path:models/answer.sql+']
    assert run.call_args.args[0][1:4] == ['run', '--select', 'path:models/answer.sql+']


def test_same_content_rewrite_does_not_cause_extra_build(tmp_path):
    before = project(tmp_path)
    proof = checkpoint(tmp_path)
    (tmp_path / 'models/answer.sql').write_text('select 1 as answer', encoding='utf-8')
    with patch(RUNNER + '.subprocess.run') as run:
        _, result = _harness_finalize_candidate(tmp_path, before=before, dbt_executable='dbt',
                                               materialization_checkpoint=proof)
    assert not result['attempted']
    assert result['revision_evidence'] == 'no_changes_since_recorded_dbt_run'
    run.assert_not_called()


@pytest.mark.parametrize('change', ['macro', 'config', 'deleted_model'])
def test_broad_or_deleted_dependencies_require_full_project_build(tmp_path, change):
    before = project(tmp_path)
    proof = checkpoint(tmp_path)
    if change == 'macro':
        (tmp_path / 'macros').mkdir()
        (tmp_path / 'macros/helper.sql').write_text('{% macro helper() %}1{% endmacro %}', encoding='utf-8')
    elif change == 'config':
        (tmp_path / 'dbt_project.yml').write_text('name: demo', encoding='utf-8')
    else:
        (tmp_path / 'models/answer.sql').unlink()
    with patch(RUNNER + '.subprocess.run', return_value=Mock(returncode=0, stdout='ok', stderr='')):
        _, result = _harness_finalize_candidate(tmp_path, before=before, dbt_executable='dbt',
                                               materialization_checkpoint=proof)
    assert result['attempted']
    assert result['selection'] == []


def test_legacy_changed_database_without_receipt_is_not_claimed_verified(tmp_path):
    before = project(tmp_path)
    checkpoint(tmp_path)
    with patch(RUNNER + '.subprocess.run') as run:
        _, result = _harness_finalize_candidate(tmp_path, before=before, dbt_executable='dbt')
    assert not result['attempted']
    assert result['revision_evidence'] == 'unavailable'
    run.assert_not_called()


@pytest.mark.parametrize('budget_exhausted', [False, True])
@pytest.mark.parametrize('build_success', [False, True])
def test_runner_never_submits_old_database_after_failed_latest_materialization(
        tmp_path, budget_exhausted, build_success):
    root = tmp_path / 'spider2-dbt'
    workspace = root / 'examples/demo001'
    project(workspace)
    (workspace / 'dbt_project.yml').write_text('name: demo\nprofile: demo\n', encoding='utf-8')
    (workspace / 'profiles.yml').write_text('demo: {}', encoding='utf-8')
    tasks = root / 'examples/spider2-dbt.jsonl'
    tasks.write_text(json.dumps({'instance_id': 'demo001', 'instruction': 'Build the model.', 'type': 'DBT'}) + '\n')

    class Generator:
        backend_name = 'our'
        model = 'fake'
        dbt_executable = 'dbt'

        def __init__(self):
            self.runtime_metadata = {}

        def run(self, task, *, workspace):
            self.runtime_metadata['dbt_materialization_checkpoint'] = checkpoint(workspace)
            (workspace / 'models/answer.sql').write_text('select 2 as answer', encoding='utf-8')
            self.runtime_metadata['step_budget_exhausted'] = budget_exhausted
            return '', {'input_tokens': 7, 'output_tokens': 3, 'cached_input_tokens': 0}, []

    def build(command, **kwargs):
        if build_success:
            (Path(kwargs['cwd']) / 'demo.duckdb').write_bytes(b'latest materialization')
        return Mock(returncode=0 if build_success else 1, stdout='ok' if build_success else '', stderr='broken SQL')

    with patch(RUNNER + '.subprocess.run', side_effect=build) as run:
        record = run_tasks(data_path=tasks, spider2_dbt_root=root, task_ids=['demo001'],
            generator=Generator(), output_path=tmp_path / 'records.jsonl', run_id='offline',
            submission_dir=tmp_path / 'submission')[0]
    assert run.call_count == 1
    if build_success:
        assert record.error_class is None
        assert (tmp_path / 'submission/demo001/demo.duckdb').read_bytes() == b'latest materialization'
    else:
        assert record.error_class == 'agent_failure'
        assert 'refusing a stale DuckDB' in record.error
        assert not list((tmp_path / 'submission').rglob('*.duckdb'))


def test_empty_dbt_selection_does_not_validate_stale_candidate(tmp_path):
    before = project(tmp_path)
    proof = checkpoint(tmp_path)
    (tmp_path / 'models/answer.sql').write_text('select 2', encoding='utf-8')
    with patch(RUNNER + '.subprocess.run', return_value=Mock(returncode=0, stdout='Nothing to do.', stderr='')):
        _, result = _harness_finalize_candidate(tmp_path, before=before, dbt_executable='dbt',
                                               materialization_checkpoint=proof)
    assert result['attempted'] and not result['success']


def test_reverting_to_initial_sql_still_invalidates_intermediate_database(tmp_path):
    before = project(tmp_path)
    (tmp_path / 'models/answer.sql').write_text('select 2 as answer', encoding='utf-8')
    proof = checkpoint(tmp_path)
    (tmp_path / 'models/answer.sql').write_text('select 1 as answer', encoding='utf-8')
    with patch(RUNNER + '.subprocess.run', return_value=Mock(returncode=0, stdout='ok', stderr='')) as run:
        _, result = _harness_finalize_candidate(tmp_path, before=before, dbt_executable='dbt',
                                               materialization_checkpoint=proof)
    run.assert_called_once()
    assert result['attempted'] and result['success']


def test_selective_build_cannot_certify_unbuilt_changed_model(tmp_path):
    before = project(tmp_path)
    (tmp_path / 'models/answer.sql').write_text('select 2', encoding='utf-8')
    (tmp_path / 'models/unbuilt.sql').write_text('select 3', encoding='utf-8')
    generator = OurDbtGenerator(model='fake', api_base='http://offline.invalid', api_key='unused', dbt_executable='dbt')
    with patch(RUNNER + '.subprocess.run', return_value=Mock(returncode=0, stdout='ok', stderr='')):
        generator._run_dbt(tmp_path, {'command': 'run', 'options': ['--select', 'answer', '--vars', '{factor: 2}']})
    (tmp_path / 'demo.duckdb').write_bytes(b'only answer was built')
    with patch(RUNNER + '.subprocess.run', return_value=Mock(returncode=0, stdout='ok', stderr='')) as run:
        _, result = _harness_finalize_candidate(tmp_path, before=before, dbt_executable='dbt',
            materialization_checkpoint=generator.runtime_metadata['dbt_materialization_checkpoint'])
    assert result['attempted']
    assert result['selection'] == ['path:models/answer.sql+', 'path:models/unbuilt.sql+']
    assert result['preserved_options'] == ['--vars', '{factor: 2}']
    assert run.call_args.args[0][2:4] == ['--vars', '{factor: 2}']


def test_failed_latest_invocation_keeps_its_vars_not_previous_successful_vars(tmp_path):
    before = project(tmp_path)
    generator = OurDbtGenerator(model='fake', api_base='http://offline.invalid', api_key='unused', dbt_executable='dbt')
    with patch(RUNNER + '.subprocess.run', return_value=Mock(returncode=0, stdout='ok', stderr='')):
        generator._run_dbt(tmp_path, {'command': 'run', 'options': ['--vars', '{factor: 1}']})
    with patch(RUNNER + '.subprocess.run', return_value=Mock(returncode=1, stdout='', stderr='failed')):
        generator._run_dbt(tmp_path, {'command': 'run', 'options': ['--vars', '{factor: 2}']})
    (tmp_path / 'demo.duckdb').write_bytes(b'partially changed')
    with patch(RUNNER + '.subprocess.run', return_value=Mock(returncode=0, stdout='ok', stderr='')):
        _, result = _harness_finalize_candidate(tmp_path, before=before, dbt_executable='dbt',
            materialization_checkpoint=generator.runtime_metadata['dbt_materialization_checkpoint'],
            materialization_attempt=generator.runtime_metadata['last_dbt_materialization_attempt'])
    assert result['preserved_options'] == ['--vars', '{factor: 2}']


def test_first_failed_build_cannot_hide_behind_partially_changed_database(tmp_path):
    before = project(tmp_path)
    (tmp_path / 'demo.duckdb').write_bytes(b'partial build')
    with patch(RUNNER + '.subprocess.run', return_value=Mock(returncode=1, stdout='', stderr='failed')) as run:
        _, result = _harness_finalize_candidate(tmp_path, before=before, dbt_executable='dbt',
            materialization_attempt={'command': 'run', 'options': []})
    run.assert_called_once()
    assert result['attempted'] and not result['success']


def test_seed_edit_uses_build_instead_of_a_run_that_leaves_seed_stale(tmp_path):
    before = project(tmp_path)
    proof = checkpoint(tmp_path)
    (tmp_path / 'seeds').mkdir()
    (tmp_path / 'seeds/input.csv').write_text('value\n2\n', encoding='utf-8')
    with patch(RUNNER + '.subprocess.run', return_value=Mock(returncode=0, stdout='ok', stderr='')) as run:
        _, result = _harness_finalize_candidate(tmp_path, before=before, dbt_executable='dbt',
                                               materialization_checkpoint=proof)
    assert result['command'] == 'dbt build'
    assert run.call_args.args[0][1] == 'build'


def test_build_only_options_and_selection_aliases_are_handled_without_losing_vars(tmp_path):
    before = project(tmp_path)
    proof = checkpoint(tmp_path)
    (tmp_path / 'models/answer.sql').write_text('select 2', encoding='utf-8')
    attempt = {'command': 'build', 'options': ['--model', 'answer', '-sother', '--store-failures', '--vars', '{x: 1}']}
    with patch(RUNNER + '.subprocess.run', return_value=Mock(returncode=0, stdout='ok', stderr='')) as run:
        _, result = _harness_finalize_candidate(tmp_path, before=before, dbt_executable='dbt',
            materialization_checkpoint=proof, materialization_attempt=attempt)
    assert result['command'] == 'dbt build'
    assert result['preserved_options'] == ['--store-failures', '--vars', '{x: 1}']
    assert run.call_args.args[0][1] == 'build'


def test_prepared_input_bindings_do_not_expand_refresh_to_unrelated_models(tmp_path):
    before = project(tmp_path)
    (tmp_path / 'models/binding.sql').write_text('select * from raw_input', encoding='utf-8')
    initial = _materialization_revision(_snapshot(tmp_path))['inputs']
    proof = checkpoint(tmp_path)
    proof['coverage'] = 'unverified_options'
    (tmp_path / 'models/answer.sql').write_text('select 2 as answer', encoding='utf-8')
    with patch(RUNNER + '.subprocess.run', return_value=Mock(returncode=0, stdout='ok', stderr='')):
        _, result = _harness_finalize_candidate(tmp_path, before=before, dbt_executable='dbt',
            materialization_checkpoint=proof, initial_inputs=initial)
    assert result['selection'] == ['path:models/answer.sql+']


def test_only_hash_verified_owned_binding_retirement_changes_prepared_baseline():
    from tableflow_bench.extraction.spider2_dbt.module_adapter import reconcile_preparation_revision
    baseline = {'owned.sql': 'expected', 'edited.sql': 'current', 'real.sql': 'same'}
    rows = [{'removed_path': 'owned.sql', 'removed_sha256': 'expected', 'policy': 'real_model_replaces_harness_passthrough_only'},
            {'removed_path': 'edited.sql', 'removed_sha256': 'different', 'policy': 'real_model_replaces_harness_passthrough_only'},
            {'removed_path': 'real.sql', 'removed_sha256': 'same', 'policy': 'not_owned'}]
    reconcile_preparation_revision(baseline, rows)
    assert baseline == {'edited.sql': 'current', 'real.sql': 'same'}


def execution_artifacts(root, child_status='success', manifest_invocation='fresh'):
    target = root / 'target'
    target.mkdir()
    manifest = {'metadata': {'invocation_id': manifest_invocation}, 'nodes': {
        'model.a': {'resource_type': 'model', 'original_file_path': 'models/a.sql', 'depends_on': {'nodes': []}},
        'model.b': {'resource_type': 'model', 'original_file_path': 'models/b.sql', 'depends_on': {'nodes': ['model.a']}},
        'test.bad': {'resource_type': 'test', 'original_file_path': 'models/schema.yml', 'depends_on': {'nodes': ['model.a']}}}}
    results = {'metadata': {'invocation_id': 'fresh'}, 'results': [
        {'unique_id': 'model.a', 'status': 'success'}, {'unique_id': 'model.b', 'status': child_status},
        {'unique_id': 'test.bad', 'status': 'fail'}]}
    (target / 'manifest.json').write_text(json.dumps(manifest))
    (target / 'run_results.json').write_text(json.dumps(results))


def test_failed_public_test_does_not_mean_models_were_not_materialized(tmp_path):
    execution_artifacts(tmp_path)
    result = _dbt_materialization_evidence(tmp_path, None, ['models/a.sql'], ['path:models/a.sql+'])
    assert result['verified']
    assert result['failed_tests'] == ['test.bad']


def test_skipped_downstream_output_cannot_be_certified_current(tmp_path):
    execution_artifacts(tmp_path, child_status='skipped')
    result = _dbt_materialization_evidence(tmp_path, None, ['models/a.sql'], ['path:models/a.sql+'])
    assert not result['verified']


def test_old_execution_files_cannot_validate_new_failed_command(tmp_path):
    import hashlib
    execution_artifacts(tmp_path)
    previous = hashlib.sha256((tmp_path / 'target/run_results.json').read_bytes()).hexdigest()
    assert not _dbt_materialization_evidence(tmp_path, previous, [], [])['verified']


def test_execution_artifacts_from_different_commands_are_not_combined(tmp_path):
    execution_artifacts(tmp_path, manifest_invocation='different')
    assert not _dbt_materialization_evidence(tmp_path, None, [], [])['verified']


@pytest.mark.parametrize('mode', ['project_actions', 'native_tools'])
def test_budget_request_error_keeps_current_actions_not_previous_task(tmp_path, mode):
    project(tmp_path)
    from tableflow_bench.extraction.spider2_dbt.models import Spider2DbtTask
    generator = OurDbtGenerator(model='fake', api_base='http://offline.invalid', api_key='unused',
        dbt_executable='dbt', agent_mode=mode, max_turns=3, completion_grace_turns=0)
    generator.runtime_metadata.update(last_actions=[{'action': 'old_task'}],
                                      dbt_materialization_checkpoint={'old_task': True})
    decision = {'action': 'read_file', 'arguments': {'path': 'models/answer.sql'}}
    if mode == 'native_tools':
        sequence = [(decision, {}, {}), RuntimeError('budget exhausted')]
        method = '_request_native_tools'
    else:
        sequence = [(decision, {}), RuntimeError('budget exhausted')]
        method = '_request_action'
    with patch.object(generator, method, side_effect=sequence), pytest.raises(RuntimeError, match='budget exhausted'):
        generator.run(Spider2DbtTask.from_mapping({'instance_id': 'fake', 'instruction': 'Build.', 'type': 'DBT'}),
                      workspace=tmp_path)
    assert [event['action'] for event in generator.runtime_metadata['last_actions']] == ['read_file']
    assert 'dbt_materialization_checkpoint' not in generator.runtime_metadata


def test_real_dbt_refreshes_latest_model_and_downstream_without_model_calls(tmp_path, monkeypatch):
    executable = Path(__file__).resolve().parents[4] / '.venv-spider-dbt/Scripts/dbt.exe'
    if not executable.is_file():
        pytest.skip('Optional local DuckDB DBT environment is not installed.')
    monkeypatch.setenv('DBT_SEND_ANONYMOUS_USAGE_STATS', 'false')
    monkeypatch.setenv('DBT_VERSION_CHECK', 'false')
    (tmp_path / 'models').mkdir()
    (tmp_path / 'models/answer.sql').write_text('select 1 as answer', encoding='utf-8')
    (tmp_path / 'models/downstream.sql').write_text(
        "select answer * 10 as value from {{ ref('answer') }}", encoding='utf-8')
    (tmp_path / 'dbt_project.yml').write_text(
        'name: demo\nversion: "1.0.0"\nconfig-version: 2\nprofile: demo\n'
        'model-paths: [models]\nmodels:\n  demo:\n    +materialized: table\n', encoding='utf-8')
    (tmp_path / 'profiles.yml').write_text(
        'demo:\n  target: dev\n  outputs:\n    dev:\n      type: duckdb\n'
        f"      path: '{(tmp_path / 'demo.duckdb').as_posix()}'\n      threads: 1\n", encoding='utf-8')
    duckdb.connect(str(tmp_path / 'demo.duckdb')).close()
    before = _snapshot(tmp_path)
    generator = OurDbtGenerator(model='fake', api_base='http://offline.invalid', api_key='unused',
                               dbt_executable=str(executable))
    with patch('requests.sessions.Session.request', side_effect=AssertionError('No API permitted')):
        built = generator._run_dbt(tmp_path, {'command': 'run'})
        assert built['validation_success'], built['output']
        (tmp_path / 'models/answer.sql').write_text('select 2 as answer', encoding='utf-8')
        _, refreshed = _harness_finalize_candidate(tmp_path, before=before,
            dbt_executable=str(executable),
            materialization_checkpoint=generator.runtime_metadata['dbt_materialization_checkpoint'])
    assert refreshed['success'], refreshed['output_tail']
    assert refreshed['selection'] == ['path:models/answer.sql+']
    with duckdb.connect(str(tmp_path / 'demo.duckdb'), read_only=True) as db:
        assert db.execute('select answer from answer').fetchone() == (2,)
        assert db.execute('select value from downstream').fetchone() == (20,)
    (tmp_path / 'seeds').mkdir()
    (tmp_path / 'seeds/input.csv').write_text('answer\n1\n', encoding='utf-8')
    (tmp_path / 'models/answer.sql').write_text("select answer from {{ ref('input') }}", encoding='utf-8')
    with patch('requests.sessions.Session.request', side_effect=AssertionError('No API permitted')):
        seeded = generator._run_dbt(tmp_path, {'command': 'build'})
        assert seeded['validation_success'], seeded['output']
        (tmp_path / 'seeds/input.csv').write_text('answer\n2\n', encoding='utf-8')
        _, rebuilt = _harness_finalize_candidate(tmp_path, before=before,
            dbt_executable=str(executable),
            materialization_checkpoint=generator.runtime_metadata['dbt_materialization_checkpoint'])
    assert rebuilt['success'], rebuilt['output_tail']
    assert rebuilt['command'] == 'dbt build'
    with duckdb.connect(str(tmp_path / 'demo.duckdb'), read_only=True) as db:
        assert db.execute('select answer from input').fetchone() == (2,)
        assert db.execute('select value from downstream').fetchone() == (20,)
    (tmp_path / 'models/answer.sql').write_text(
        "select answer from {{ ref('input') }} union all select answer from {{ ref('input') }}", encoding='utf-8')
    (tmp_path / 'models/schema.yml').write_text(
        'version: 2\nmodels:\n  - name: downstream\n    columns:\n      - name: value\n        tests: [unique]\n', encoding='utf-8')
    with patch('requests.sessions.Session.request', side_effect=AssertionError('No API permitted')):
        _, duplicate = _harness_finalize_candidate(tmp_path, before=before,
            dbt_executable=str(executable),
            materialization_checkpoint=generator.runtime_metadata['dbt_materialization_checkpoint'])
    assert duplicate['returncode'] != 0
    assert not duplicate['validation_success']
    assert duplicate['success'] and duplicate['materialization_evidence']['verified']
    assert duplicate['materialization_evidence']['failed_tests']
    with duckdb.connect(str(tmp_path / 'demo.duckdb'), read_only=True) as db:
        assert db.execute('select answer from answer order by answer').fetchall() == [(2,), (2,)]
        assert db.execute('select value from downstream order by value').fetchall() == [(20,), (20,)]
