from copy import deepcopy
import json
from unittest.mock import patch

import duckdb
import pytest
import sqlglot
from sqlglot import exp

from tableflow.extraction.core.provided_relation import prepare_provided_relation


def relation(**changes):
    return {'name': 'report', 'namespace': ['main'], 'input_alias': 'provided_report',
            'columns': ['id', 'amount', 'extra'],
            'provenance': {'origin': 'provided_at_start', 'source_sha256': 'a' * 64,
                           'snapshot_sha256': 'b' * 64, 'roundtrip_verified': True}, **changes}


def plan(relations=None, **options):
    return prepare_provided_relation('report', [relation()] if relations is None else relations,
                                     allow_reuse=True, **options)


def test_opt_in_returns_only_star_from_the_snapshot_alias_without_model_calls():
    result = plan(required_columns=['id', 'amount'])
    assert result['status'] == 'candidate'
    assert result['sql'] == 'SELECT * FROM "provided_report"'
    assert result['model_calls'] == result['data_queries'] == 0
    assert not result['data_modified'] and not result['business_correctness_certified']
    tree = sqlglot.parse_one(result['sql'], read='duckdb')
    assert isinstance(tree, exp.Select) and len(tree.selects) == 1 and isinstance(tree.selects[0], exp.Star)
    assert tree.args['from_'].this.name == 'provided_report'
    assert not any(tree.args.get(key) for key in ('where', 'group', 'having', 'order', 'limit', 'distinct', 'joins'))


@pytest.mark.parametrize('opt_in', [False, None, 0, 1, 'true'])
def test_same_name_and_even_good_provenance_do_not_authorize_reuse(opt_in):
    result = prepare_provided_relation('report', [relation()], allow_reuse=opt_in)
    assert result['status'] == 'unsupported' and result['reason'] == 'reuse_not_enabled'
    assert result['sql'] is None


def test_missing_relation_does_not_choose_an_alternative_by_columns():
    assert plan([relation(name='other')])['reason'] == 'requested_relation_not_found'
    assert plan([])['reason'] == 'requested_relation_not_found'


def test_ambiguous_name_across_namespaces_is_never_ranked_by_provenance():
    candidates = [relation(), relation(namespace=['other'], input_alias='other_report')]
    assert plan(candidates)['reason'] == 'ambiguous_requested_identity'
    result = plan(candidates, requested_namespace=['main'])
    assert result['status'] == 'candidate' and result['input_alias'] == 'provided_report'
    assert plan(candidates, requested_namespace='missing')['reason'] == 'requested_relation_not_found'


def test_duplicate_identity_refused_even_when_one_snapshot_is_unvalidated():
    second = relation(input_alias='other_alias', provenance={})
    assert plan([relation(), second])['reason'] == 'ambiguous_requested_identity'


def test_case_collisions_cannot_hide_identity_or_alias_ambiguity():
    assert plan([relation(), relation(name='REPORT')])['reason'] == 'ambiguous_requested_identity'
    assert plan([relation(), relation(name='other', input_alias='PROVIDED_REPORT')])['reason'] == 'ambiguous_input_alias'


def test_columns_are_membership_requirements_not_projection_or_alias_repair():
    result = plan(required_columns=['ID', 'id', 'amount', 'amount'])
    assert result['status'] == 'candidate' and result['columns'] == ['id', 'amount', 'extra']
    assert result['sql'] == 'SELECT * FROM "provided_report"'
    missing = plan(required_columns=['not_present'])
    assert missing['reason'] == 'missing_required_columns' and missing['missing_columns'] == ['not_present']
    assert missing['sql'] is None


@pytest.mark.parametrize('columns', [None, [], ['id', 'ID'], ['id', 'id'], [{'name': 'id'}], ['']])
def test_missing_or_ambiguous_observed_schema_is_refused(columns):
    assert plan([relation(columns=columns)])['status'] == 'unsupported'


@pytest.mark.parametrize('provenance', [None, {}, {'origin': 'agent_generated'}, {'origin': 'provided_at_start'}])
def test_provenance_and_hashes_are_required(provenance):
    result = plan([relation(provenance=provenance)])
    assert result['status'] == 'unsupported' and result['sql'] is None


@pytest.mark.parametrize('field,value', [
    ('source_sha256', ''), ('source_sha256', 'a' * 63), ('snapshot_sha256', 'g' * 64),
    ('snapshot_sha256', None), ('roundtrip_verified', None), ('roundtrip_verified', False),
    ('roundtrip_verified', 1), ('roundtrip_verified', 'true'), ('origin', 'current_after_agent_edits'),
])
def test_snapshot_attestation_is_strict(field, value):
    entry = relation()
    entry['provenance'][field] = value
    assert plan([entry])['status'] == 'unsupported'


@pytest.mark.parametrize('options', [
    {'required_columns': 'id'}, {'required_columns': [None]}, {'requested_namespace': []},
    {'requested_namespace': ['main', '']},
])
def test_invalid_contracts_fail_closed(options):
    assert plan(**options)['status'] == 'unsupported'


@pytest.mark.parametrize('changes', [{'namespace': None}, {'name': ''}, {'input_alias': ''},
                                   {'input_alias': 'bad\x00alias'}])
def test_catalog_identity_must_be_explicit_and_safe(changes):
    assert plan([relation(**changes)])['reason'] == 'invalid_relation_catalog'


def test_identifier_quoting_does_not_parse_alias_as_sql_or_a_path():
    alias = 'snapshot"; DROP TABLE source; --.data'
    result = plan([relation(input_alias=alias)])
    statements = sqlglot.parse(result['sql'], read='duckdb')
    assert len(statements) == 1
    assert statements[0].args['from_'].this.name == alias


def test_caller_inputs_are_not_mutated_and_unrelated_labels_are_not_forwarded():
    entry = relation()
    entry.update(correct=True, expected_rows=99, preview=['SECRET_CELL'])
    entry['provenance'].update(grader_score=1, api_key='SECRET_KEY')
    original = deepcopy(entry)
    with patch('requests.sessions.Session.request', side_effect=AssertionError('Offline only')):
        result = plan([entry])
    assert entry == original
    serialized = json.dumps(result)
    assert 'SECRET' not in serialized and 'grader' not in serialized and 'expected_rows' not in serialized
    assert result['status'] == 'candidate' and not result['business_correctness_certified']


def test_grader_labels_cannot_rescue_invalid_snapshot_provenance():
    entry = relation(provenance={'origin': 'provided_at_start', 'correct': True, 'grader_score': 1})
    assert plan([entry])['status'] == 'unsupported'


def test_execution_preserves_duplicate_rows_nulls_extra_columns_and_empty_relations():
    result = plan(required_columns=['id', 'amount'])
    with duckdb.connect(config={'enable_external_access': 'false'}) as db:
        db.execute('CREATE TABLE provided_report(id INTEGER, amount INTEGER, extra VARCHAR)')
        db.execute("INSERT INTO provided_report VALUES (1,4,'a'),(1,4,'a'),(2,NULL,NULL)")
        rows = db.execute(result['sql']).fetchall()
        assert rows == [(1, 4, 'a'), (1, 4, 'a'), (2, None, None)]
        assert [item[0] for item in db.description] == ['id', 'amount', 'extra']
        db.execute('DELETE FROM provided_report')
        assert db.execute(result['sql']).fetchall() == []
