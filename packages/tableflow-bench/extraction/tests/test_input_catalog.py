"""Portable public input alternatives, without model calls or hidden labels."""

from pathlib import Path
from unittest.mock import patch

import duckdb
import pytest

from tableflow.extraction import prepare_input_catalog, inline_logical_inputs
from tableflow.extraction.core.native_engine import execute_native_sql


@pytest.fixture
def data(tmp_path):
    path = tmp_path / 'people.parquet'
    with duckdb.connect() as db:
        db.execute("COPY (SELECT * FROM (VALUES (1,'A'),(2,NULL),(2,NULL)) t(id,name)) TO '"
                   + path.as_posix() + "' (FORMAT PARQUET)")
    source = {'name': 'people', 'type': 'parquet', 'connection_config': {
        'file_path': str(path), 'table_name': 'people'}}
    return [source]


def test_catalog_preserves_original_and_exact_optional_population(data, tmp_path):
    definitions = [{'name': 'eligible', 'sql': 'SELECT * FROM people WHERE id=2'}]
    with patch('requests.sessions.Session.request', side_effect=AssertionError('No network')):
        result = prepare_input_catalog(data, definitions, ['people'], candidate_inputs=['eligible'],
                                       cache_directory=tmp_path / 'cache')
    assert result['status'] == 'prepared'
    assert [spec['name'] for spec in result['preferred_datasources']] == ['people', 'eligible']
    assert result['input_catalog']['selected_candidates'] == ['eligible']
    original = execute_native_sql(result['preferred_datasources'], 'SELECT * FROM people')
    alternative = execute_native_sql(result['preferred_datasources'], 'SELECT * FROM eligible')
    expanded = execute_native_sql(data, inline_logical_inputs('SELECT * FROM eligible', result['prepared_definitions']))
    assert len(original) == 3 and len(alternative) == len(expanded) == 2
    assert alternative['name'].isna().sum() == 2
    with duckdb.connect() as db:
        db.register('prepared', alternative)
        db.register('expanded', expanded)
        assert db.execute('SELECT count(*) FROM ((SELECT * FROM prepared EXCEPT ALL SELECT * FROM expanded) '
                          'UNION ALL (SELECT * FROM expanded EXCEPT ALL SELECT * FROM prepared)) d').fetchone()[0] == 0
    assert all(row['roundtrip_mismatches'] == row['native_loader_mismatches'] == 0 for row in result['evidence'])


def test_bad_candidate_leaves_primary_successful_without_mutation(data, tmp_path):
    definitions = [{'name': 'danger', 'sql': 'DELETE FROM people'}]
    result = prepare_input_catalog(data, definitions, ['people'], candidate_inputs=['danger'],
                                   cache_directory=tmp_path / 'cache')
    assert result['status'] == 'prepared' and result['input_catalog']['selected_candidates'] == []
    assert result['input_catalog']['skipped_candidates'][0]['name'] == 'danger'
    assert len(execute_native_sql(result['preferred_datasources'], 'SELECT * FROM people')) == 3


def test_missing_primary_is_not_repaired_by_a_good_candidate(data, tmp_path):
    result = prepare_input_catalog(data, [], ['absent'], candidate_inputs=['people'], cache_directory=tmp_path / 'cache')
    assert result['status'] == 'unsupported'
    assert result['input_catalog']['state'] == 'base_unavailable'
    assert result['preferred_datasources'] == data


def test_candidate_limit_case_duplicates_and_primary_identity(data, tmp_path):
    definitions = [{'name': f'part{i}', 'sql': f'SELECT * FROM people WHERE id={i}'} for i in (1, 2, 3)]
    result = prepare_input_catalog(data, definitions, ['people'],
        candidate_inputs=['PEOPLE', 'part1', 'PART1', 'part2', 'part3'], cache_directory=tmp_path / 'cache')
    assert result['input_catalog']['selected_candidates'] == ['part1', 'part2']
    assert result['input_catalog']['skipped_candidates'] == [{'name': 'part3', 'reason': 'candidate_count_limit'}]


def test_zero_candidates_never_executes_optional_definitions(data, tmp_path):
    result = prepare_input_catalog(data, [{'name': 'bad', 'sql': 'SELECT * FROM unavailable'}], ['people'],
        candidate_inputs=['bad'], maximum_candidates=0, cache_directory=tmp_path / 'cache')
    assert result['status'] == 'prepared' and result['preferred_datasources'] == data
    assert not (tmp_path / 'cache').exists()


def test_combined_graph_limit_is_preserved_for_portable_sql(data, tmp_path):
    definitions = [{'name': 'base', 'sql': 'SELECT * FROM people'},
                   {'name': 'extra', 'sql': 'SELECT * FROM people WHERE id=2'}]
    result = prepare_input_catalog(data, definitions, ['base'], candidate_inputs=['extra'],
        maximum_definitions=1, cache_directory=tmp_path / 'cache')
    assert result['status'] == 'prepared'
    assert [row['name'] for row in result['preferred_datasources']] == ['base']
    assert result['input_catalog']['skipped_candidates'][0]['reason'] == 'combined_definition_limit'


def test_failed_candidate_also_consumes_the_optional_preparation_allowance(data, tmp_path):
    definitions = [{'name': 'bad', 'sql': 'SELECT * FROM absent'},
                   {'name': 'a', 'sql': 'SELECT * FROM people WHERE id=1'},
                   {'name': 'b', 'sql': 'SELECT * FROM people WHERE id=2'}]
    result = prepare_input_catalog(data, definitions, ['people'], candidate_inputs=['bad', 'a', 'b'],
        maximum_candidates=2, cache_directory=tmp_path / 'cache')
    assert result['input_catalog']['candidate_preparation_attempts'] == 2
    assert result['input_catalog']['selected_candidates'] == ['a']
    assert result['input_catalog']['skipped_candidates'][-1] == {'name': 'b', 'reason': 'candidate_count_limit'}


@pytest.mark.parametrize('count,seconds', [(3, 5), (-1, 5), (True, 5), (2, 0), (2, float('nan')), (2, True)])
def test_invalid_limits_fail_before_preparing(data, tmp_path, count, seconds):
    with pytest.raises(ValueError):
        prepare_input_catalog(data, [], ['people'], cache_directory=tmp_path,
                              maximum_candidates=count, candidate_timeout_seconds=seconds)
