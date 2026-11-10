import json

import duckdb
import pytest

from tableflow.extraction.core.declared_plan import prepare_declared_candidate, candidate_execution_evidence


def test_filtered_upstream_population_duplicates_and_nulls_are_preserved():
    definition = 'SELECT id, amount FROM people WHERE role = \'seller\''
    sql = 'SELECT id, SUM(amount) AS total FROM sellers GROUP BY id ORDER BY id'
    result = prepare_declared_candidate(sql, available_inputs=['people'],
        definitions=[{'name': 'sellers', 'sql': definition}], required_columns=['id', 'total'])
    assert result['status'] == 'candidate' and result['model_calls'] == 0
    with duckdb.connect() as db:
        db.execute('CREATE TABLE people(id INTEGER, amount INTEGER, role VARCHAR)')
        db.execute("INSERT INTO people VALUES (1,4,'seller'), (1,4,'seller'), (2,NULL,'seller'), (3,100,'buyer')")
        expected = db.execute('WITH sellers AS (' + definition + ') ' + sql).fetchall()
        assert db.execute(result['sql']).fetchall() == expected == [(1, 8), (2, None)]


def test_cte_shadowing_and_qualified_input_are_not_mistaken_for_external_sources():
    query = 'WITH data AS (SELECT 2 AS id) SELECT data.id, x.amount FROM data JOIN main.items x USING(id)'
    result = prepare_declared_candidate(query, available_inputs=['items'], required_columns=['id', 'amount'])
    assert result['status'] == 'candidate' and result['input_aliases'] == ['items']


@pytest.mark.parametrize('query', [
    "SELECT * FROM read_csv('secret.csv')", 'COPY items TO \'out.csv\'',
    'DELETE FROM items RETURNING *', 'SELECT * FROM other_db.main.items',
    'SELECT * FROM items; SELECT 1', 'SELECT * INTO output FROM items',
    'SELECT CURRENT_DATE FROM items', 'SELECT random() FROM items',
])
def test_unsupported_or_unsafe_plan_is_not_executed_or_accepted(query):
    result = prepare_declared_candidate(query, available_inputs=['items'])
    assert result['status'] == 'unsupported' and result['sql'] is None


def test_unknown_inputs_and_missing_outputs_stay_explicit():
    assert prepare_declared_candidate('select * from unknown', available_inputs=['items'])['reason'] == 'unknown_inputs'
    result = prepare_declared_candidate('select id from items', available_inputs=['items'], required_columns=['amount'])
    assert result['reason'] == 'missing_explicit_outputs'
    assert 'AS amount' not in str(result)


def test_star_columns_are_not_certified_before_execution():
    result = prepare_declared_candidate('select x.* from items x', available_inputs=['items'], required_columns=['missing'])
    assert result['status'] == 'candidate' and result['column_validation'] == 'requires_execution'


def test_repeated_required_names_are_membership_requirements_not_duplicate_output_columns():
    result = prepare_declared_candidate('select id from items', available_inputs=['items'],
                                        required_columns=['id', 'id'])
    assert result['status'] == 'candidate'
    assert result['required_columns'] == ['id', 'id']
    assert result['output_names'] == ['id']
    assert result['sql'] == 'SELECT id FROM items'


def test_cyclic_and_volatile_definitions_fall_back():
    for definitions in ([{'name': 'x', 'sql': 'select * from x'}],
                        [{'name': 'x', 'sql': 'select random() from items'}]):
        result = prepare_declared_candidate('select * from x', available_inputs=['items'], definitions=definitions)
        assert result['status'] == 'unsupported'


def test_evidence_uses_measured_shapes_not_previews_or_score_labels():
    candidate = prepare_declared_candidate('select * from items', available_inputs=['items'], required_columns=['id'])
    profiles = [{'name': 'items', 'rows': 5, 'columns': [{'name': 'id', 'dtype': 'INTEGER'}],
                 'data': ['SECRET_ROW'], 'correct': True, 'expected_rows': 3}]
    report = candidate_execution_evidence(candidate, source_profiles=profiles,
        output_columns=['id'], output_row_count=5, output_dtypes={'id': 'INTEGER'})
    serialized = json.dumps(report)
    assert report['inputs'][0]['observed_rows'] == 5
    assert report['observed_output_rows'] == 5
    assert 'SECRET_ROW' not in serialized and 'expected_rows' not in serialized
    assert report['additional_data_queries'] == 0 and not report['missing_explicit_output_columns']


def test_schema_absence_missing_contract_and_budget_are_not_hidden():
    candidate = prepare_declared_candidate('select * from items', available_inputs=['items'], required_columns=['id'])
    result = candidate_execution_evidence(candidate, source_profiles=[], output_columns=['amount'], output_row_count=0)
    assert result['inputs'][0]['status'] == 'missing_or_ambiguous_observation'
    assert result['missing_explicit_output_columns'] == ['id']
    clipped = candidate_execution_evidence(candidate, source_profiles=[], output_columns=['amount'],
                                          output_row_count=0, maximum_characters=20)
    assert clipped['status'] == 'over_budget' and 'inputs' not in clipped


@pytest.mark.parametrize('names', [[], ['items', 'ITEMS'], ['']])
def test_available_input_identity_must_be_unambiguous(names):
    with pytest.raises(ValueError):
        prepare_declared_candidate('select * from items', available_inputs=names)
