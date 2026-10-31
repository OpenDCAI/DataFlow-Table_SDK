"""Offline diagnostic categories must not be confused with official scoring."""

import importlib.util
from pathlib import Path

import duckdb
import pytest


spec = importlib.util.spec_from_file_location('cohort_diagnostics', Path(__file__).with_name('diagnose_cohort.py'))
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


@pytest.fixture
def database(tmp_path):
    paths = [tmp_path / (name + '.duckdb') for name in ('reference', 'candidate')]
    for path in paths:
        with duckdb.connect(str(path)) as connection:
            connection.execute('CREATE TABLE output AS SELECT * FROM (VALUES (1, 10), (2, NULL)) t(id, value)')
    with duckdb.connect() as connection:
        for name, path in zip(('reference', 'candidate'), paths):
            connection.execute('ATTACH ' + module.literal(path) + ' AS ' + name)
        yield connection


def test_row_count_and_missing_table_are_separate(database):
    database.execute('DELETE FROM candidate.main.output WHERE id = 2')
    assert module.table_diagnostics(database, 'output', [], 100)['category'] == 'row_count_mismatch'
    database.execute('DROP TABLE candidate.main.output')
    assert module.table_diagnostics(database, 'output', [], 100)['category'] == 'missing_output_table'


def test_values_nulls_duplicates_and_checked_columns(database):
    assert module.table_diagnostics(database, 'output', [], 100)['category'] == 'no_exact_named_column_difference_found'
    database.execute('UPDATE candidate.main.output SET value = 0 WHERE value IS NULL')
    assert module.table_diagnostics(database, 'output', [], 100)['category'] == 'equal_count_value_difference'
    assert module.table_diagnostics(database, 'output', [0], 100)['category'] == 'no_exact_named_column_difference_found'
    database.execute('UPDATE candidate.main.output SET id = 1')
    assert module.table_diagnostics(database, 'output', [0], 100)['category'] == 'equal_count_value_difference'


def test_deep_check_is_bounded(database):
    assert module.table_diagnostics(database, 'output', [], 1)['category'] == 'equal_count_deep_check_skipped'


def test_schema_difference_is_diagnostic_not_official_score(database):
    database.execute('ALTER TABLE candidate.main.output RENAME value TO another_name')
    result = module.table_diagnostics(database, 'output', [], 100)
    assert result['category'] == 'named_output_schema_difference'
    assert result['missing_named_columns'] == ['value']


def test_public_inventory_is_not_a_gold_or_mandatory_output_oracle(tmp_path):
    models = tmp_path / 'models'
    models.mkdir()
    (models / 'schema.yml').write_text('models:\n- name: output\n  description: Public report\n'
        '- name: optional_report\n  config:\n    enabled: false\n')
    (models / 'output.sql').write_text('SELECT 1 AS id')
    (models / 'broken.yml').write_text('models: [')
    package = tmp_path / 'dbt_packages' / 'other' / 'models'
    package.mkdir(parents=True)
    (package / 'schema.yml').write_text('models:\n- name: unrelated_dependency\n')
    result = module.public_model_inventory(tmp_path)
    by_name = {row['name']: row for row in result['models']}
    assert set(by_name) == {'output', 'optional_report'}
    assert by_name['output']['has_implementation_in_starting_project']
    assert by_name['optional_report']['declared_disabled']
    assert result['unparsed_yaml_files'] == ['models/broken.yml']


def test_original_catalog_names_in_persisted_views_remain_readable(tmp_path):
    paths = [tmp_path / side / 'league.duckdb' for side in ('gold', 'candidate')]
    for path in paths:
        path.parent.mkdir()
        with duckdb.connect(str(path)) as connection:
            connection.execute('CREATE TABLE source AS SELECT 1 AS id')
            connection.execute('CREATE VIEW output AS SELECT * FROM league.main.source')
    with duckdb.connect(str(paths[0]), read_only=True) as reference, \
            duckdb.connect(str(paths[1]), read_only=True) as candidate:
        detail = module.table_diagnostics(reference, 'output', [], 100, candidate)
    assert detail['category'] == 'no_exact_named_column_difference_found'
