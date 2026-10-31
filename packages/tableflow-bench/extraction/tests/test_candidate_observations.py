import json
from unittest.mock import patch

import duckdb
import pytest

from tableflow.extraction.core.candidate_observations import observe_candidate_database, sql_source_relations


@pytest.fixture
def database(tmp_path):
    path = tmp_path / 'candidate.duckdb'
    with duckdb.connect(str(path)) as db:
        db.execute('CREATE TABLE input(id INTEGER, amount INTEGER)')
        db.execute('INSERT INTO input VALUES (1, 10), (2, NULL)')
        db.execute('CREATE TABLE output AS SELECT id FROM input')
        db.execute("CREATE TABLE private_rows AS SELECT 'SECRET' AS data")
    return path


def test_ctes_are_not_reported_as_physical_relations():
    relations, warnings = sql_source_relations('WITH input AS (SELECT * FROM main.other) SELECT id FROM input')
    assert relations == [('', 'main', 'other')] and not warnings


def test_only_observed_counts_types_and_required_membership_are_exposed(database):
    before = database.read_bytes()
    with patch('requests.sessions.Session.request', side_effect=AssertionError('No network')):
        result = observe_candidate_database(database, {'models/output.sql': 'SELECT id FROM input'},
                                            required_by_model={'models/output.sql': ['id', 'id', 'missing']})
    model = result['models'][0]
    assert model['output_relation']['observed_rows'] == 2
    assert model['input_relations'][0]['observation']['observed_rows'] == 2
    assert model['missing_explicit_output_names'] == ['missing']
    assert 'SECRET' not in json.dumps(result) and 'private_rows' not in json.dumps(result)
    assert database.read_bytes() == before


def test_ambiguous_output_name_is_unknown_not_claimed_missing(database):
    with duckdb.connect(str(database)) as db:
        db.execute('CREATE SCHEMA other')
        db.execute('CREATE TABLE other.output(id INTEGER)')
    result = observe_candidate_database(database, {'models/output.sql': 'SELECT id FROM input'},
                                        required_by_model={'models/output.sql': ['missing']})
    model = result['models'][0]
    assert model['output_relation']['status'] == 'missing_or_ambiguous_relation'
    assert model['missing_explicit_output_names'] is None


def test_never_executes_candidate_sql_or_dynamic_file_reader(database):
    result = observe_candidate_database(database, {
        'models/output.sql': "SELECT * FROM read_csv('not_a_real_file.csv')",
        'models/mutation.sql': 'DELETE FROM input RETURNING *'})
    assert result['models'][0]['status'] == 'sql_not_resolved'
    assert result['models'][1]['warnings'] == ['Dynamic input is not introspected.']
    assert result['models'][1]['input_relations'] == []


def test_relations_have_a_hard_observation_budget(database):
    result = observe_candidate_database(database, {'models/output.sql': 'SELECT id FROM input'}, maximum_relations=1)
    assert result['relations_observed'] == 1
    assert result['models'][0]['input_relations'][0]['observation']['status'] == 'relation_budget_exhausted'


def test_oversized_evidence_is_omitted_explicitly(database):
    result = observe_candidate_database(database, {'models/output.sql': 'SELECT id FROM input'}, maximum_characters=100)
    assert result['status'] == 'over_budget' and 'models' not in result


def test_external_catalog_is_not_substituted_with_a_local_table(database):
    result = observe_candidate_database(database, {'models/output.sql': 'SELECT id FROM external.main.input'})
    assert result['models'][0]['input_relations'][0]['observation']['status'] == 'missing_or_ambiguous_relation'


def test_unsafe_artifact_paths_are_refused(database):
    with pytest.raises(ValueError, match='Unsafe model path'):
        observe_candidate_database(database, {'../output.sql': 'SELECT id FROM input'})
