"""Explicit result contracts reject known violations, not infer hidden answers."""

from copy import deepcopy
from decimal import Decimal
import json
import random
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import numpy as np
import pandas as pd
import pytest
import duckdb

from tableflow.extraction import ExtractionEntry, validate_output_contract
from tableflow.extraction.core.output_contract import normalize_output_contract, output_contract_documentation, output_contract_feedback
from tableflow.extraction.core.output_contract import output_contract_repair_evidence
from tableflow.extraction.agents.openai_sql_agent import OpenAISQLAgent


@pytest.fixture(autouse=True)
def offline():
    with patch('requests.sessions.Session.request', side_effect=AssertionError('Network forbidden')):
        yield


def result(rows, columns=None, count=None):
    return {'columns': list(columns if columns is not None else rows[0] if rows else []),
            'data': rows, 'row_count': len(rows) if count is None else count}


@pytest.mark.parametrize('operator', ['UNION ALL', 'INTERSECT', 'EXCEPT'])
def test_set_operation_projection_supports_installed_sqlglot_scope(operator):
    from tableflow.extraction.core.output_contract import declared_projection_columns
    assert declared_projection_columns(f'SELECT a FROM first_table {operator} SELECT b FROM second_table') == ['a']
    assert declared_projection_columns(f'SELECT a FROM first_table {operator} SELECT b, c FROM second_table') == []


@pytest.mark.parametrize('attribute', ['union_scopes', 'set_operation_scopes'])
def test_scope_api_compatibility_does_not_change_projection_semantics(monkeypatch, attribute):
    import sqlglot
    import sqlglot.optimizer.scope as scopes
    from tableflow.extraction.core.output_contract import declared_projection_columns
    left = scopes.build_scope(sqlglot.parse_one('SELECT a FROM first_table'))
    right = scopes.build_scope(sqlglot.parse_one('SELECT b FROM second_table'))
    tree = SimpleNamespace(expression=sqlglot.parse_one('SELECT a FROM first_table UNION ALL SELECT b FROM second_table'),
                           outer_columns=[], **{attribute: [left, right]})
    monkeypatch.setattr(scopes, 'build_scope', lambda value: tree)
    assert declared_projection_columns('SELECT a FROM first_table UNION ALL SELECT b FROM second_table') == ['a']


def test_all_constraints_are_checked_and_no_values_or_rows_are_changed():
    data = result([{'id': 1, 'name': None}, {'id': 1, 'name': 'PRIVATE VALUE'}, {'id': 2, 'name': None}])
    before = deepcopy(data)
    report = validate_output_contract(data, {'required_columns': ['id', 'name', 'missing'],
        'not_null': ['name'], 'unique': [['id']], 'minimum_rows': 5})
    assert report['status'] == 'violated'
    assert {row['kind'] for row in report['violations']} == {'missing_columns', 'not_null', 'unique', 'minimum_rows'}
    assert next(row for row in report['violations'] if row['kind'] == 'unique')['violating_rows'] == 2
    assert next(row for row in report['violations'] if row['kind'] == 'not_null')['violating_rows'] == 2
    assert data == before
    assert 'PRIVATE VALUE' not in json.dumps(report)
    assert 'PRIVATE VALUE' not in output_contract_feedback(report)
    assert len(output_contract_feedback(report)) < 2400
    assert 'NOT proof of business correctness' in report['scope']


def test_duplicate_keys_are_compound_and_sql_null_distinct():
    data = result([{'tenant': 'a', 'id': 1}, {'tenant': 'b', 'id': 1},
                   {'tenant': 'a', 'id': None}, {'tenant': 'a', 'id': None}])
    assert validate_output_contract(data, {'unique': [['tenant', 'id']]})['status'] == 'passed'
    assert validate_output_contract(data, {'unique': [['id']]})['status'] == 'violated'
    assert validate_output_contract(data, {'unique': [['tenant', 'id']], 'not_null': ['id']})['status'] == 'violated'


def test_numeric_keys_match_without_collapsing_strings_or_boolean_values():
    data = result([{'id': 1}, {'id': Decimal('1.00')}, {'id': np.float64(1)}, {'id': '1'}, {'id': True}])
    report = validate_output_contract(data, {'unique': [['id']]})
    assert report['violations'] == [{'kind': 'unique', 'columns': ['id'], 'violating_rows': 3, 'duplicate_groups': 1}]


def test_caller_can_match_sql_identifier_case_without_changing_values_or_schema():
    data = result([{'ID': 1, 'LABEL': 'A'}, {'ID': 2, 'LABEL': 'a'}])
    before = deepcopy(data)
    contract = {'required_columns': ['id', 'label'], 'not_null': ['id'],
                'unique': [['label']], 'case_sensitive_columns': False}
    assert validate_output_contract(data, contract)['status'] == 'passed'
    assert validate_output_contract(data, {**contract, 'case_sensitive_columns': True})['status'] == 'violated'
    assert data == before


def test_case_insensitive_lookup_retains_null_and_duplicate_checks():
    data = result([{'ID': 1}, {'ID': 1}, {'ID': None}])
    report = validate_output_contract(data, {'not_null': ['id'], 'unique': [['id']], 'case_sensitive_columns': False})
    assert report['violations'] == [
        {'kind': 'not_null', 'columns': ['id'], 'violating_rows': 1},
        {'kind': 'unique', 'columns': ['id'], 'violating_rows': 2, 'duplicate_groups': 1}]


def test_case_ambiguous_result_schema_is_not_certified():
    data = result([{'ID': 1, 'id': 2}])
    report = validate_output_contract(data, {'required_columns': ['id'], 'case_sensitive_columns': False})
    assert report['status'] == 'unverified' and not report['violations']


def test_sql_identifier_policy_does_not_conflate_non_ascii_characters():
    with duckdb.connect() as database:
        database.execute('CREATE TABLE result AS SELECT 1 AS "CAF\u00c9"')
        assert database.execute('SELECT "caf\u00c9" FROM result').fetchone() == (1,)
        with pytest.raises(duckdb.BinderException):
            database.execute('SELECT "caf\u00e9" FROM result')
    data = result([{'CAF\u00c9': 1}])
    report = validate_output_contract(data, {'required_columns': ['caf\u00e9'], 'case_sensitive_columns': False})
    assert report['status'] == 'violated'
    assert validate_output_contract(data, {'required_columns': ['caf\u00c9'], 'case_sensitive_columns': False})['status'] == 'passed'


@pytest.mark.parametrize('contract', [
    {'case_sensitive_columns': 'false'}, {'case_sensitive_columns': 0},
    {'case_sensitive_columns': False, 'required_columns': ['ID', 'id']},
    {'case_sensitive_columns': False, 'unique': [['ID', 'id']]},
])
def test_invalid_or_ambiguous_case_policy_is_rejected(contract):
    with pytest.raises(ValueError):
        normalize_output_contract(contract)


@pytest.mark.parametrize('datatype,values', [
    ('BIGINT', [None, -1, 0, 1, 3]),
    ('HUGEINT', [None, 2 ** 100, 2 ** 100 + 1, -2 ** 100]),
    ('DOUBLE', [None, -1.5, 0.0, -0.0, 1.0, float('inf')]),
    ('DECIMAL(18,4)', [None, Decimal('0'), Decimal('1.25'), Decimal('-1.25')]),
    ('VARCHAR', [None, '', ' ', 'Alice', 'alice']),
    ('BOOLEAN', [None, True, False]),
])
def test_full_result_constraint_counts_match_duckdb_for_typed_scalar_keys(datatype, values):
    rng = random.Random(421)
    with duckdb.connect(config={'threads': '1'}) as db:
        db.execute('CREATE TABLE inputs (a ' + datatype + ', b INTEGER)')
        for _ in range(12):
            db.execute('DELETE FROM inputs')
            rows = [(rng.choice(values), rng.choice([None, 0, 1, 2])) for _ in range(rng.randint(1, 50))]
            db.executemany('INSERT INTO inputs VALUES (?,?)', rows)
            actual = db.execute('SELECT * FROM inputs').fetchall()
            payload = result([dict(zip(('a', 'b'), row)) for row in actual])
            report = validate_output_contract(payload, {'not_null': ['a'], 'unique': [['a', 'b']]})
            nulls = db.execute('SELECT count(*) FROM inputs WHERE a IS NULL').fetchone()[0]
            duplicates, groups = db.execute('SELECT coalesce(sum(n),0),count(*) FROM '
                '(SELECT count(*) n FROM inputs WHERE a IS NOT NULL AND b IS NOT NULL '
                'GROUP BY a,b HAVING count(*)>1)').fetchone()
            expected = []
            if nulls:
                expected.append({'kind': 'not_null', 'columns': ['a'], 'violating_rows': nulls})
            if duplicates:
                expected.append({'kind': 'unique', 'columns': ['a', 'b'],
                                 'violating_rows': duplicates, 'duplicate_groups': groups})
            assert report['violations'] == expected
            assert report['status'] == ('violated' if expected else 'passed')
            rng.shuffle(payload['data'])
            assert validate_output_contract(payload, {'not_null': ['a'], 'unique': [['a', 'b']]}) == report


def test_nullable_scalars_and_nested_non_null_values():
    data = result([{'value': np.nan}, {'value': pd.NA}, {'value': pd.NaT}, {'value': Decimal('NaN')},
                   {'value': []}, {'value': {'nested': None}}, {'value': ''}, {'value': 0}])
    report = validate_output_contract(data, {'not_null': ['value']})
    assert report['violations'][0]['violating_rows'] == 4
    assert validate_output_contract(data, {'unique': [['value']]})['status'] == 'unverified'


def test_empty_result_is_vacuously_valid_only_without_minimum_rows():
    empty = result([], ['id'])
    assert validate_output_contract(empty, {'not_null': ['id'], 'unique': [['id']]})['status'] == 'passed'
    assert validate_output_contract(empty, {'not_null': ['id'], 'minimum_rows': 1})['status'] == 'violated'
    assert validate_output_contract(empty, {})['status'] == 'not_applicable'


@pytest.mark.parametrize('data', [None, result([{'id': 1}], count=100),
    result([{'other': 1}], ['id']), result([{'id': 1}], ['id', 'id']), {'data': [], 'columns': ['id']}])
def test_partial_or_ambiguous_results_are_never_certified(data):
    report = validate_output_contract(data, {'required_columns': ['id']})
    assert report['status'] == 'unverified' and report['unverified']


@pytest.mark.parametrize('contract', [None, {'unknown': []}, {'not_null': 'id'}, {'unique': ['id']},
    {'unique': [[]]}, {'minimum_rows': -1}, {'minimum_rows': True}, {'required_columns': ['id', 'id']},
    {'not_null': ['']}, {'not_null': [1]}])
def test_invalid_contracts_fail_before_any_model_or_source_access(contract):
    with pytest.raises(ValueError):
        normalize_output_contract(contract)


def test_constraints_are_visible_before_generation_and_existing_docs_are_preserved():
    contract = normalize_output_contract({'not_null': ['name']})
    original = json.dumps({'public_model_contract': {'description': 'People with completed purchases.'}})
    payload = json.loads(output_contract_documentation(original, contract))
    assert payload['public_model_contract']['description'] == 'People with completed purchases.'
    assert payload['explicit_caller_output_contract'] == contract
    assert json.loads(output_contract_documentation('Original plain documentation', contract))['description'] == 'Original plain documentation'
    assert output_contract_documentation(original, normalize_output_contract({})) == original
    with pytest.raises(ValueError, match='Conflicting'):
        output_contract_documentation(json.dumps({'explicit_caller_output_contract': {}}), contract)


@pytest.mark.parametrize('mode,success', [('observe', True), ('enforce', False)])
def test_real_public_entry_checks_native_result_without_any_automatic_model_retry(tmp_path, mode, success):
    file = tmp_path / 'people.csv'
    file.write_text('id,name\n1,Alice\n2,\n', encoding='utf-8')
    entry = ExtractionEntry(model_name='offline', fast_model_name='offline', pipeline_mode='hybrid',
        fast_api_base='http://offline.invalid/v1', fast_api_key='offline', max_turns=1)
    seen = []
    def chat(self, messages, **kwargs):
        seen.append(json.dumps(messages))
        return {'content': json.dumps({'sql': 'SELECT id,name FROM people'}),
                'usage': {'input_tokens': 10, 'output_tokens': 3, 'total_tokens': 13, 'cost': 0}}
    with patch.object(OpenAISQLAgent, '_chat', new=chat):
        response = entry.extract(question='Return all people.', datasource_specs=[{'name': 'people', 'type': 'csv',
            'connection_config': {'file_path': str(file), 'table_name': 'people'}}],
            output_contract={'required_columns': ['id', 'name'], 'not_null': ['name']}, output_contract_mode=mode)
    assert len(seen) == 1
    assert 'explicit_caller_output_contract' in seen[0] and 'not_null' in seen[0]
    assert response['success'] is success
    assert response['output_contract_validation']['status'] == 'violated'
    assert response['query_result_data']['row_count'] == 2
    assert len(response['query_result_data']['data']) == 2
    assert file.read_text() == 'id,name\n1,Alice\n2,\n'
    if not success:
        assert response['error_type'] == 'output_contract_violated'
        evidence = response['output_contract_repair_evidence']
        assert evidence['candidate_sql'] == response['last_sql']
        assert evidence['validation']['violations'] == response['output_contract_validation']['violations']
        assert not evidence['accepted_for_delivery'] and evidence['model_calls'] == 0
    else:
        assert 'output_contract_repair_evidence' not in response


def test_repair_evidence_keeps_full_candidate_or_hash_never_an_executable_prefix():
    original = {'success': False, 'last_sql': 'SELECT name FROM customers',
                'output_contract_validation': {'status': 'violated', 'violations': [{'kind': 'unique', 'columns': ['name']}],
                                               'unverified': []}}
    before = deepcopy(original)
    full = output_contract_repair_evidence(original)
    bounded = output_contract_repair_evidence(original, maximum_sql_characters=10)
    assert full['candidate_sql'] == original['last_sql']
    assert not bounded['candidate_sql_included'] and 'candidate_sql' not in bounded
    assert full['candidate_sql_sha256'] == bounded['candidate_sql_sha256']
    assert original == before and 'data' not in full
    assert output_contract_repair_evidence({**original, 'success': True}) is None
    assert output_contract_repair_evidence({**original, 'last_sql': ''}) is None
    with pytest.raises(ValueError):
        output_contract_repair_evidence(original, maximum_sql_characters=0)


def test_real_entry_matches_explicit_sql_column_policy_without_rewriting_result(tmp_path):
    file = tmp_path / 'people.csv'
    file.write_text('id,name\n1,Alice\n2,Bob\n', encoding='utf-8')
    entry = ExtractionEntry(model_name='offline', fast_model_name='offline', pipeline_mode='hybrid',
        fast_api_base='http://offline.invalid/v1', fast_api_key='offline', max_turns=1)
    with patch.object(OpenAISQLAgent, '_chat', return_value={
            'content': '{"sql":"SELECT id AS ID,name AS NAME FROM people"}', 'usage': {}}) as chat:
        response = entry.extract(question='Return all people.', datasource_specs=[{
            'name': 'people', 'type': 'csv', 'connection_config': {'file_path': str(file), 'table_name': 'people'}}],
            output_contract={'required_columns': ['id', 'name'], 'not_null': ['id'], 'unique': [['id']],
                             'case_sensitive_columns': False})
    assert response['success'] and chat.call_count == 1
    assert response['output_contract_validation']['status'] == 'passed'
    assert response['query_result_data']['columns'] == ['ID', 'NAME']
    assert response['query_result_data']['data'] == [{'ID': 1, 'NAME': 'Alice'}, {'ID': 2, 'NAME': 'Bob'}]


def test_common_entry_guard_also_checks_non_native_results_without_mutating_agent_output():
    data = {'success': True, 'query_result_data': result([{'id': 1}, {'id': 1}]), 'last_sql': 'SELECT id FROM records'}
    original = deepcopy(data)
    entry = ExtractionEntry(model_name='offline', pipeline_mode='claude')
    agent = SimpleNamespace(run=AsyncMock(return_value=data))
    with patch.object(entry, '_build_agent', return_value=agent):
        response = entry.extract(question='Records', datasource_specs=[], output_contract={'unique': [['id']]})
    assert not response['success'] and data == original
    assert response['last_sql'] == original['last_sql']
    assert agent.run.await_count == 1


def test_default_path_and_original_extraction_failures_are_preserved():
    entry = ExtractionEntry(model_name='offline', pipeline_mode='claude')
    original = {'success': False, 'error': 'Original SQL failure.', 'query_result_data': None}
    agent = SimpleNamespace(run=AsyncMock(return_value=original))
    with patch.object(entry, '_build_agent', return_value=agent):
        assert entry.extract(question='Test', datasource_specs=[]) is original
        response = entry.extract(question='Test', datasource_specs=[], output_contract={'required_columns': ['id']})
    assert response['error'] == original['error']
    assert response['output_contract_validation']['status'] == 'not_evaluated'


def test_invalid_entry_contract_cannot_spend_a_request():
    entry = ExtractionEntry(model_name='offline', pipeline_mode='claude')
    with patch.object(entry, '_build_agent', side_effect=AssertionError('Do not create an agent')):
        with pytest.raises(ValueError):
            entry.extract(question='Test', datasource_specs=[], output_contract={'unique': ['id']})
        with pytest.raises(ValueError):
            entry.extract(question='Test', datasource_specs=[], output_contract_mode='guess')


def test_real_entry_passes_a_valid_nullable_result_without_narrowing_it(tmp_path):
    file = tmp_path / 'records.csv'
    file.write_text('id,name\n1,Alice\n2,\n', encoding='utf-8')
    entry = ExtractionEntry(model_name='offline', fast_model_name='offline', pipeline_mode='hybrid',
        fast_api_base='http://offline.invalid/v1', fast_api_key='offline', max_turns=1)
    with patch.object(OpenAISQLAgent, '_chat', return_value={'content': '{"sql":"SELECT id,name FROM records"}',
                                                           'usage': {}}) as chat:
        response = entry.extract(question='Return all records.', datasource_specs=[{'name': 'records', 'type': 'csv',
            'connection_config': {'file_path': str(file), 'table_name': 'records'}}],
            output_contract={'not_null': ['id'], 'unique': [['id']], 'minimum_rows': 1})
    assert response['success'] and chat.call_count == 1
    assert response['output_contract_validation']['status'] == 'passed'
    assert response['query_result_data']['row_count'] == 2
