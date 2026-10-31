from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import duckdb
import pytest

from extraction.spider2_dbt.provided_completion import plan_provided_database, trial_proof_ready
from extraction.spider2_dbt.module_adapter import ModuleDbtGenerator
from extraction.spider2_dbt.runner import OurDbtGenerator, _snapshot, _provided_deliverable

ROOT = Path(__file__).resolve().parents[4]


@pytest.fixture
def workspace(tmp_path):
    root = tmp_path / 'project'
    (root / 'models').mkdir(parents=True)
    (root / 'dbt_project.yml').write_text('name: sample\nversion: 1.0\nconfig-version: 2\n')
    (root / 'models/schema.yml').write_text('models:\n- name: report\n  columns:\n  - name: id\n')
    with duckdb.connect(str(root / 'sample.duckdb')) as db:
        db.execute('CREATE TABLE report AS SELECT 1 AS id')
    return root


def generator(mode='all_missing'):
    return ModuleDbtGenerator(model='offline', api_base='http://offline.invalid/v1', api_key='offline',
        dbt_executable='dbt', source_root=ROOT / 'src', provided_completion_mode=mode)


def test_explicit_opt_in_required(workspace):
    assert plan_provided_database(workspace)['reason'] == 'reuse_not_enabled'
    assert plan_provided_database(workspace, allow_reuse=True)['status'] == 'ready'


def test_model_impl_means_no_missing_contract_and_no_complete_route(workspace):
    (workspace / 'models/report.sql').write_text('SELECT 2 AS id')
    assert plan_provided_database(workspace, allow_reuse=True)['reason'] == 'no_missing_declared_models'


def test_one_uncovered_model_blocks_whole_database_route(workspace):
    file = workspace / 'models/schema.yml'
    file.write_text(file.read_text() + '- name: absent\n  columns:\n  - name: id\n')
    assert plan_provided_database(workspace, allow_reuse=True)['reason'] == 'missing_or_ambiguous_provided_relation'


def test_no_columns_is_not_guessed_as_complete(workspace):
    (workspace / 'models/schema.yml').write_text('models:\n- name: report\n')
    assert plan_provided_database(workspace, allow_reuse=True)['reason'] == 'missing_explicit_column_contract'


def test_missing_column_is_not_filled(workspace):
    (workspace / 'models/schema.yml').write_text('models:\n- name: report\n  columns:\n  - name: missing\n')
    assert plan_provided_database(workspace, allow_reuse=True)['reason'] == 'incomplete_provided_columns'


def test_disabled_model_does_not_create_missing_work(workspace):
    file = workspace / 'models/schema.yml'
    file.write_text(file.read_text() + '- name: absent\n  config:\n    enabled: false\n')
    assert plan_provided_database(workspace, allow_reuse=True)['status'] == 'ready'


def test_invalid_or_ambiguous_yaml_blocks_completion(workspace):
    file = workspace / 'models/invalid.yml'
    file.write_text('models: [')
    assert plan_provided_database(workspace, allow_reuse=True)['status'] == 'unsupported'
    file.write_text((workspace / 'models/schema.yml').read_text())
    assert plan_provided_database(workspace, allow_reuse=True)['reason'] == 'ambiguous_public_model_identity'


def test_project_enabled_rules_are_not_guessed(workspace):
    (workspace / 'dbt_project.yml').write_text('name: sample\nmodels:\n  sample:\n    +enabled: true\n')
    assert plan_provided_database(workspace, allow_reuse=True)['status'] == 'unsupported'


def test_public_paths_cannot_escape_workspace(workspace):
    (workspace / 'dbt_project.yml').write_text('name: sample\nmodel-paths: [../elsewhere]\n')
    assert plan_provided_database(workspace, allow_reuse=True)['reason'] == 'unsafe_model_path'


def test_same_named_relations_across_schemas_are_ambiguous(workspace):
    with duckdb.connect(str(workspace / 'sample.duckdb')) as db:
        db.execute('CREATE SCHEMA other')
        db.execute('CREATE TABLE other.report AS SELECT 2 AS id')
    assert plan_provided_database(workspace, allow_reuse=True)['reason'] == 'missing_or_ambiguous_provided_relation'


def test_real_module_run_returns_baseline_without_model_or_sql_generation(workspace):
    before = _snapshot(workspace)
    agent = generator()
    with patch.object(OurDbtGenerator, 'run', side_effect=AssertionError('No model run')), \
            patch('requests.sessions.Session.request', side_effect=AssertionError('No network')):
        requested, usage, actions = agent.run(SimpleNamespace(instruction='Return the report.'), workspace=workspace)
    assert usage == {'input_tokens': 0, 'output_tokens': 0, 'cached_input_tokens': 0}
    assert actions[0]['action'] == 'reuse_provided_database'
    assert _snapshot(workspace) == before
    assert not agent.module_calls
    assert agent.runtime_metadata['pipeline'] == 'provided_input_database_reuse_baseline'
    assert _provided_deliverable(workspace, requested, before, agent) == 'sample.duckdb'


def test_baseline_does_not_inherit_old_modeled_task_provenance(workspace):
    agent = generator()
    for key in ('provided_relations', 'provided_relation_attempts', 'workspace_preparation',
                'harness_finalization', 'source_binding_promotions', 'public_context_policy'):
        agent.runtime_metadata[key] = {'old_task': True}
    agent.run(SimpleNamespace(instruction='Return report.'), workspace=workspace)
    for key in ('provided_relations', 'provided_relation_attempts', 'workspace_preparation',
                'harness_finalization', 'source_binding_promotions', 'public_context_policy'):
        assert key not in agent.runtime_metadata


def test_mode_off_does_not_silently_submit_starting_input(workspace):
    agent = generator('off')
    with patch.object(OurDbtGenerator, 'run', return_value=('', {}, [])) as normal:
        with pytest.raises(RuntimeError, match='No public ExtractionEntry'):
            agent.run(SimpleNamespace(instruction='Return report.'), workspace=workspace)
    normal.assert_called_once()
    assert not agent.runtime_metadata.get('provided_database_delivery')


def test_changed_database_or_contract_is_not_a_valid_baseline_delivery(workspace):
    before = _snapshot(workspace)
    agent = generator()
    requested, _, _ = agent.run(SimpleNamespace(instruction='Return report.'), workspace=workspace)
    with duckdb.connect(str(workspace / 'sample.duckdb')) as db:
        db.execute('INSERT INTO report VALUES (2)')
    with pytest.raises(ValueError, match='modified'):
        _provided_deliverable(workspace, requested, before, agent)


def test_mode_and_initial_snapshot_are_mandatory_even_with_a_receipt(workspace):
    before = _snapshot(workspace)
    agent = generator()
    requested, _, _ = agent.run(SimpleNamespace(instruction='Return report.'), workspace=workspace)
    agent.provided_completion_mode = 'off'
    with pytest.raises(ValueError, match='Unverified'):
        _provided_deliverable(workspace, requested, before, agent)
    agent.provided_completion_mode = 'all_missing'
    with pytest.raises(ValueError, match='initial workspace'):
        _provided_deliverable(workspace, requested, {}, agent)


def test_stale_receipt_and_pipeline_do_not_leak_to_next_task(workspace):
    agent = generator()
    agent.run(SimpleNamespace(instruction='Return report.'), workspace=workspace)
    (workspace / 'models/report.sql').write_text('SELECT 2 AS id')
    with patch.object(OurDbtGenerator, 'run', return_value=('', {}, [])):
        with pytest.raises(RuntimeError, match='No public ExtractionEntry'):
            agent.run(SimpleNamespace(instruction='Different task.'), workspace=workspace)
    assert not agent.runtime_metadata.get('provided_database_delivery')
    assert agent.runtime_metadata['pipeline'] == 'project_harness_with_public_extraction_module'


def test_no_model_preflight_requires_explicit_matching_mode(workspace):
    proof = {'ready_for_model': False, 'ready_for_trial': True,
        'pipeline': 'provided_input_database_reuse_baseline',
        'provided_completion_probe': plan_provided_database(workspace, allow_reuse=True)}
    assert trial_proof_ready(proof, 'all_missing')
    assert not trial_proof_ready(proof, 'off')
    proof['provided_completion_probe']['covered_models'] = []
    assert not trial_proof_ready(proof, 'all_missing')
    assert trial_proof_ready({'ready_for_model': True})
    assert not trial_proof_ready({'ready_for_model': 'false'})
