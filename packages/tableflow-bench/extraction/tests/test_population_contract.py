"""A narrow population discrepancy can trigger at most one evidence-based review."""

import json
from unittest.mock import patch

import pytest

from tableflow.extraction.agents.openai_sql_agent import OpenAISQLAgent
from tableflow.extraction.config import ExtractionConfig
from tableflow.extraction.core.population_contract import diagnose_population
from tableflow.extraction.core.population_contract import diagnose_relationship_roles
from tableflow.extraction.core.population_contract import diagnose_unsupported_key_shifts
from tableflow.extraction.core.population_contract import diagnose_output_roles
from tableflow.extraction.tools.core_tools import CoreToolContext


@pytest.fixture
def context(tmp_path):
    specs = []
    for name, csv in [('people', 'id,name\n1,Ada\n2,Bo\n3,Cy\n'), ('students', 'person_id\n1\n3\n')]:
        path = tmp_path / (name + '.csv')
        path.write_text(csv, encoding='utf-8')
        specs.append({'name': name, 'type': 'csv', 'connection_config': {'file_path': str(path), 'table_name': name}})
    return CoreToolContext(question='Return the names of students.', datasource_specs=specs, required_columns=['name'])


def reply(value):
    return {'content': json.dumps(value), 'usage': {'input_tokens': 10, 'output_tokens': 3}}


def test_population_finding_is_specific_and_does_not_require_hidden_labels(context):
    result = diagnose_population(context.question, context.schema_payload(), 'SELECT name FROM people')
    assert len(result) == 1 and result[0]['candidate_entity_sources'] == ['students']
    assert result[0]['selected_tables'] == ['people']


@pytest.mark.parametrize('question,sql', [
    ('Return names of students.', 'SELECT p.name FROM people p JOIN students s ON p.id=s.person_id'),
    ('Return names of students.', 'WITH x AS (SELECT * FROM students) SELECT p.name FROM people p JOIN x ON p.id=x.person_id'),
    ('List names containing "names of students".', 'SELECT name FROM people'),
    ('List all people.', 'SELECT name FROM people'),
])
def test_valid_membership_other_intents_and_quoted_literals_do_not_trigger(context, question, sql):
    assert not diagnose_population(question, context.schema_payload(), sql)


def test_provider_attribute_on_selected_source_does_not_force_an_unnecessary_join(context):
    schema = context.schema_payload()
    schema['tables'][0]['columns'].append({'name': 'student_status'})
    assert not diagnose_population(context.question, schema, 'SELECT name FROM people WHERE student_status=1')


def test_specific_discrepancy_uses_one_review_and_accounts_for_both_calls(context):
    agent = OpenAISQLAgent(ExtractionConfig(max_turns=1, fast_population_review=True))
    correction = {'decision': 'revise', 'issue': 'The student membership relation was missing.',
                  'sql': 'SELECT p.name AS name FROM people p JOIN students s ON p.id=s.person_id'}
    with patch.object(agent, '_chat', side_effect=[reply({'sql': 'SELECT name FROM people'}), reply(correction)]) as chat:
        result = agent.run(question=context.question, runtime=context)
    assert chat.call_count == 2 and chat.call_args.kwargs == {'max_tokens': 1800}
    assert result['query_result_data']['data'] == [{'name': 'Ada'}, {'name': 'Cy'}]
    assert result['llm_input_tokens'] == 20
    assert result['semantic_review_history'][0]['accepted']
    packet = json.loads(chat.call_args.args[0][1]['content'])
    assert packet['specific_diagnostics'][0]['requested_entity'] == 'students'
    assert packet['relationship_observations']


def test_clear_membership_query_does_not_add_model_calls(context):
    agent = OpenAISQLAgent(ExtractionConfig(max_turns=1, fast_population_review=True))
    sql = 'SELECT p.name AS name FROM people p JOIN students s ON p.id=s.person_id'
    with patch.object(agent, '_chat', return_value=reply({'sql': sql})) as chat:
        result = agent.run(question=context.question, runtime=context)
    assert result['success'] and chat.call_count == 1


def test_invalid_correction_does_not_destroy_an_executable_initial_result(context):
    agent = OpenAISQLAgent(ExtractionConfig(max_turns=1, fast_population_review=True))
    with patch.object(agent, '_chat', side_effect=[reply({'sql': 'SELECT name FROM people'}),
            reply({'decision': 'revise', 'issue': 'Need a membership relation.', 'sql': 'SELECT missing FROM people'})]) as chat:
        result = agent.run(question=context.question, runtime=context)
    assert chat.call_count == 2 and result['last_sql'] == 'SELECT name FROM people'
    assert len(result['query_result_data']['data']) == 3
    assert not result['semantic_review_history'][0]['accepted']


def test_competing_related_id_role_uses_an_aligned_hypothesis_not_only_numeric_overlap():
    schema = {'tables': [
        {'name': 'registrations', 'columns': [{'name': 'Registration_ID'},
            {'name': 'k0', 'alignment_label_hypothesis': {'candidate_label': 'Student_ID', 'aligned_records': 5}}]},
        {'name': 'students', 'columns': [{'name': 'k1'}]},
    ]}
    sql = 'SELECT * FROM registrations r JOIN students s ON TRY_CAST(r.Registration_ID AS BIGINT)=s.k1'
    findings = diagnose_relationship_roles(schema, sql)
    assert len(findings) == 1 and findings[0]['candidate_column'] == 'k0'
    assert not diagnose_relationship_roles(schema, sql.replace('r.Registration_ID', 'r.k0'))
    schema['tables'][0]['columns'][1].pop('alignment_label_hypothesis')
    assert not diagnose_relationship_roles(schema, sql)


def test_complex_scopes_are_left_unverified_instead_of_guessing_alias_bindings():
    schema = {'tables': []}
    assert not diagnose_relationship_roles(schema, 'WITH x AS (SELECT 1) SELECT * FROM x')


def test_opposite_column_label_can_expose_abbreviated_identifier_role_conflict():
    schema = {'tables': [
        {'name': 'events', 'columns': [{'name': 'event_id'}, {'name': 'r_id'}]},
        {'name': 'catalog', 'columns': [{'name': 'k1', 'alignment_label_hypothesis': {'candidate_label': 'r_id'}}]},
    ]}
    result = diagnose_relationship_roles(schema, 'SELECT * FROM events e JOIN catalog c ON e.event_id=c.k1')
    assert len(result) == 1 and result[0]['candidate_column'] == 'r_id'


def test_identifier_shift_requires_an_actionable_format_alternative_and_no_documented_rule():
    sql = 'SELECT * FROM a JOIN b ON a.parent_id-10000=b.id-20000'
    assert diagnose_unsupported_key_shifts({}, sql, has_format_alternative=True)
    assert not diagnose_unsupported_key_shifts({}, sql, has_format_alternative=False)
    assert not diagnose_unsupported_key_shifts({'semantic_context': 'Identifiers use documented offsets.'},
                                              sql, has_format_alternative=True)
    assert not diagnose_unsupported_key_shifts({}, sql, has_format_alternative=True, question='Join IDs with an offset.')


@pytest.mark.parametrize('sql', [
    'SELECT * FROM a JOIN b ON a.id=b.id',
    'SELECT * FROM a JOIN b ON a.id-0=b.id',
    "SELECT * FROM a JOIN b ON a.created_at + INTERVAL '1 hour'=b.created_at",
])
def test_plain_keys_zero_shifts_and_date_arithmetic_are_not_identifier_shift_findings(sql):
    assert not diagnose_unsupported_key_shifts({}, sql, has_format_alternative=True)


@pytest.mark.parametrize('sql', [
    'SELECT name FROM students s WHERE s.k1 IN (SELECT r.Registration_ID FROM registrations r)',
    'WITH summary AS (SELECT AVG(score) AS n FROM registrations) '
    'SELECT s.name FROM students s JOIN registrations r ON s.k1=r.Registration_ID',
])
def test_role_diagnostics_cover_in_subqueries_and_queries_with_unrelated_ctes(sql):
    schema = {'tables': [
        {'name': 'registrations', 'columns': [{'name': 'Registration_ID'},
            {'name': 'k0', 'alignment_label_hypothesis': {'candidate_label': 'Student_ID'}}]},
        {'name': 'students', 'columns': [{'name': 'k1'}]}]}
    result = diagnose_relationship_roles(schema, sql)
    assert len(result) == 1 and result[0]['candidate_column'] == 'k0'


def test_aliases_reused_in_independent_subqueries_are_not_mixed():
    schema = {'tables': [{'name': 'students', 'columns': [{'name': 'id'}]},
        {'name': 'catalog', 'columns': [{'name': 'id'}]}]}
    assert not diagnose_relationship_roles(schema, 'SELECT * FROM students x WHERE x.id IN (SELECT x.id FROM catalog x)')


def test_descriptive_output_binding_finding_is_specific_not_a_numeric_code_ban():
    schema = {'tables': [{'name': 'locations', 'columns': [
        {'name': 'k0', 'dtype': 'int64', 'sample_values': ['1', '2']},
        {'name': 'field_9', 'dtype': 'str', 'sample_values': ['north', 'south']}]}]}
    result = diagnose_output_roles(schema, 'SELECT l.k0 AS location_name FROM locations l')
    assert result[0]['used_column'] == 'k0' and result[0]['textual_candidates'] == ['field_9']
    assert 'legitimately be numeric' in result[0]['scope']
    assert not diagnose_output_roles(schema, 'SELECT field_9 AS location_name FROM locations')
    assert not diagnose_output_roles(schema, 'SELECT k0 AS location_id FROM locations')
    assert not diagnose_output_roles(schema, 'SELECT SUM(k0) AS total FROM locations')


def test_legitimate_numeric_code_can_be_kept_after_one_advisory_review(tmp_path):
    path = tmp_path / 'codes.csv'
    path.write_text('k0,name\n1,Ada\n2,Bo\n3,Cy\n', encoding='utf-8')
    ctx = CoreToolContext(question='Return all codes.', required_columns=['code'], datasource_specs=[
        {'name': 'codes', 'type': 'csv', 'connection_config': {'file_path': str(path), 'table_name': 'codes'}}])
    agent = OpenAISQLAgent(ExtractionConfig(max_turns=1, fast_population_review=True, fast_evidence_checks=True))
    sql = 'SELECT k0 AS code FROM codes'
    with patch.object(agent, '_chat', side_effect=[reply({'sql': sql}),
             reply({'decision': 'keep', 'issue': 'The numeric code is intentional.'})]) as chat:
        result = agent.run(question=ctx.question, runtime=ctx)
    assert result['success'] and chat.call_count == 2
    assert result['last_sql'] == sql
    assert result['query_result_data']['data'] == [{'code': 1}, {'code': 2}, {'code': 3}]


def test_named_foreign_key_alternative_does_not_require_an_anonymous_alignment_label():
    schema = {'tables': [
        {'name': 'registrations', 'columns': [{'name': 'Registration_ID'}, {'name': 'Student_ID'}]},
        {'name': 'students', 'columns': [{'name': 'k1'}]}]}
    result = diagnose_relationship_roles(schema, 'SELECT * FROM registrations r JOIN students s ON r.Registration_ID=s.k1')
    assert len(result) == 1 and result[0]['candidate_column'] == 'Student_ID'
    assert not diagnose_relationship_roles(schema, 'SELECT * FROM registrations r JOIN students s ON r.Student_ID=s.k1')


def test_role_review_receives_a_record_aligned_alternative_to_a_disconnected_named_copy():
    schema = {'tables': [
        {'name': 'named_copy', 'columns': [{'name': 'Registration_ID'}, {'name': 'Student_ID'}]},
        {'name': 'observed', 'columns': [{'name': 'k0', 'alignment_label_hypothesis': {
            'candidate_label': 'Student_ID', 'label_source_table': 'named_copy', 'aligned_records': 7,
            'comparison': 'equal_on_aligned_records', 'record_anchor': {'column': 'course', 'other_column': 'course'}}}]},
        {'name': 'students', 'columns': [{'name': 'k1'}]}]}
    sql = 'SELECT * FROM named_copy n JOIN students s ON n.Registration_ID=s.k1'
    findings = diagnose_relationship_roles(schema, sql)
    alternative = findings[0]['aligned_source_alternatives'][0]
    assert alternative['table'] == 'observed' and alternative['column'] == 'k0'
    assert alternative['aligned_records'] == 7


def test_counter_and_rank_overlap_does_not_override_record_aligned_column_roles():
    schema = {'tables': [
        {'name': 'named', 'columns': [{'name': 'event_id'}, {'name': 'rank'}]},
        {'name': 'copy', 'columns': [
            {'name': 'field_1', 'alignment_label_hypothesis': {
                'candidate_label': 'rank', 'label_source_table': 'named', 'aligned_records': 8}},
            {'name': 'field_2', 'alignment_label_hypothesis': {
                'candidate_label': 'event_id', 'label_source_table': 'named', 'aligned_records': 8}}]}]}
    bad = 'SELECT * FROM named n JOIN copy c ON n.event_id=c.field_1'
    result = diagnose_relationship_roles(schema, bad)
    assert result[0]['kind'] == 'record_aligned_column_role_conflict'
    assert result[0]['candidate_column'] == 'field_2'
    assert not diagnose_relationship_roles(schema, bad.replace('c.field_1', 'c.field_2'))
