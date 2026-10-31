"""No-score, no-network tests for conservative whole public-model worklists."""

import hashlib
from unittest.mock import patch

import pytest

from public_model_worklist import worklist


@pytest.fixture(autouse=True)
def no_network():
    with patch('requests.sessions.Session.request', side_effect=AssertionError('Offline only')):
        yield


def project(root, *, models=2):
    (root / 'models').mkdir(parents=True)
    (root / 'dbt_project.yml').write_text('name: sample\nversion: 1\nmodels:\n  +materialized: table\n')
    (root / 'models/schema.yml').write_text('models:\n' + ''.join(
        f'- name: report_{index}\n  description: Public metrics\n  columns:\n    - name: id\n'
        for index in range(models)))
    return root


def hashes(root):
    return {path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in root.rglob('*') if path.is_file()}


def test_all_missing_models_are_listed_without_source_data_or_score_or_generation(tmp_path):
    root = project(tmp_path)
    (root / 'models/report_0.sql').write_text('select 1 as id')
    # Unrelated evaluator-like files are never consulted by the planner.
    (root / 'gold.sql').write_text('not SQL and not planning metadata')
    before = hashes(root)
    plan = worklist(root)
    assert plan['status'] == 'candidate_worklist'
    assert [row['name'] for row in plan['models']] == ['report_1']
    assert plan['models'][0]['suggested_path'] == 'models/report_1.sql'
    assert plan['models'][0]['column_names'] == ['id']
    assert not plan['execution_enabled'] and not plan['dependency_order_verified']
    assert not plan['business_correctness_verified'] and plan['model_requests'] == 0
    assert 'gold.sql' not in plan['source_hashes']
    assert hashes(root) == before


def test_too_many_missing_models_abstains_instead_of_choosing_a_favorable_subset(tmp_path):
    root = project(tmp_path, models=5)
    plan = worklist(root)
    assert plan['reason'] == 'whole_missing_set_exceeds_budget'
    assert plan['models'] == []


def test_harness_source_binding_is_not_a_business_implementation(tmp_path):
    root = project(tmp_path, models=1)
    folder = root / 'models/_tableflow_source_bindings'
    folder.mkdir()
    (folder / 'report_0.sql').write_text('select * from raw_table')
    assert worklist(root)['models'][0]['name'] == 'report_0'


def test_ambiguous_model_or_duplicate_columns_refuses_the_entire_worklist(tmp_path):
    root = project(tmp_path)
    schema = root / 'models/schema.yml'
    original = schema.read_text()
    schema.write_text(original + '- name: report_0\n  columns: [{name: id}]\n')
    assert worklist(root)['reason'] == 'ambiguous_model_identity'
    schema.write_text(original.replace('- name: id', '- name: id\n    - name: ID'))
    plan = worklist(root)
    assert plan['reason'] == 'ambiguous_output_columns' and not plan['models']


@pytest.mark.parametrize('config', ['  +enabled: true', '  +schema: analytics', '  +alias: final_output'])
def test_unresolved_project_configuration_is_not_guessed(tmp_path, config):
    root = project(tmp_path)
    (root / 'dbt_project.yml').write_text('name: sample\nmodels:\n' + config + '\n')
    assert worklist(root)['reason'] == 'unresolved_project_model_configuration'


def test_disabled_declaration_is_not_promoted_to_a_mandatory_output(tmp_path):
    root = project(tmp_path)
    schema = root / 'models/schema.yml'
    schema.write_text(schema.read_text().replace('name: report_0', 'name: report_0\n  config: {enabled: false}'))
    assert [row['name'] for row in worklist(root)['models']] == ['report_1']


def test_escape_and_malformed_metadata_refused_without_executing_templates(tmp_path):
    root = project(tmp_path)
    (root / 'dbt_project.yml').write_text('name: sample\nmodel-paths: ["../other"]\n')
    assert worklist(root)['reason'] == 'unsupported_model_paths'
    (root / 'dbt_project.yml').write_text('name: sample\n')
    (root / 'models/schema.yml').write_text('models: [')
    assert worklist(root)['status'] == 'unsupported'


def test_explicit_custom_model_root_and_python_model_are_respected(tmp_path):
    (tmp_path / 'transforms').mkdir()
    (tmp_path / 'dbt_project.yml').write_text('name: sample\nmodel-paths: [transforms]\n')
    (tmp_path / 'transforms/schema.yml').write_text('models:\n- name: first\n  columns: [{name: id}]\n'
                                                 '- name: second\n  columns: [{name: id}]\n')
    (tmp_path / 'transforms/first.py').write_text('def model(dbt, session): pass')
    plan = worklist(tmp_path)
    assert [row['name'] for row in plan['models']] == ['second']
    assert plan['models'][0]['suggested_path'] == 'transforms/second.sql'
