"""Offline counterexamples auditing current policy, not new quality claims."""

import asyncio
import json
from unittest.mock import patch

import pytest

from tableflow.extraction.agents.hybrid_sql_agent import HybridSQLAgent
from tableflow.extraction.agents.repair_agent import ClaudeRepairAgent
from tableflow.extraction.config import ExtractionConfig
from tableflow.extraction.tools.core_tools import CoreToolContext
from tableflow.extraction.tools.repair_tools import RepairToolContext, classify_failure


@pytest.fixture(autouse=True)
def offline():
    with patch('requests.sessions.Session.request', side_effect=AssertionError('No network')):
        yield


def source(tmp_path, name, text):
    path = tmp_path / (name + '.csv')
    path.write_text(text, encoding='utf-8')
    return {'name': name, 'type': 'csv', 'connection_config': {'file_path': str(path), 'table_name': name}}


def payload(response):
    return json.loads(response['content'][0]['text'])


def context(specs, question, sql, *, required=None):
    core = CoreToolContext(question=question, datasource_specs=specs, required_columns=required or [])
    core.execute_sql(sql)
    fast = {'success': bool(core.last_success), 'last_sql': sql, 'error': core.last_error,
            'query_result_data': core.last_success, 'sql_history': list(core.sql_history)}
    reasons = HybridSQLAgent._rejection_reasons(fast, required or [])
    return RepairToolContext(question=question, datasource_specs=specs, required_columns=required or [],
        fast_result=fast, escalation_reasons=reasons, config=ExtractionConfig()), core


def record(record_property, evidence):
    record_property('audit', json.dumps(evidence, ensure_ascii=False, default=str))


def test_aggregation_binder_error_is_not_routed_to_aggregation_tool(tmp_path, record_property):
    specs = [source(tmp_path, 'sales', 'region,amount\nEast,10\nWest,20\n')]
    repair, core = context(specs, 'Return total amount per region', 'SELECT region, SUM(amount) FROM sales')
    assert core.last_success is None
    assert 'group by' in core.last_error.lower()
    assert repair.packet.failure_class == 'syntax_or_binding'
    assert 'repair_bindings' in repair.allowed_tools
    assert 'build_semantic_repair_plan' not in repair.allowed_tools
    record(record_property, {'case': 'missing_group_by', 'error': core.last_error,
        'class': repair.packet.failure_class, 'allowed': repair.allowed_tools})


def test_pure_parser_error_does_not_gain_from_more_relation_tools(tmp_path, record_property):
    specs = [source(tmp_path, 'items', 'id\n1\n2\n')]
    repair, _ = context(specs, 'Return item IDs', 'SELECT ( FROM items')
    response = payload(repair.repair_bindings())
    assert response['error_type'] == 'sql_parse_error'
    assert repair.evidence_calls == 1
    record(record_property, {'case': 'parser_error', 'class': repair.packet.failure_class,
        'response': response, 'evidence_calls': repair.evidence_calls,
        'interpretation': 'Parser evidence is already available; broad join exploration is not the missing capability.'})


def test_non_join_cast_failure_has_no_candidate_from_join_focused_type_tool(tmp_path, record_property):
    specs = [source(tmp_path, 'items', 'id,code\n1,unknown\n2,12\n')]
    repair, core = context(specs, 'Return IDs whose numeric code exceeds 10',
        'SELECT id FROM items WHERE CAST(code AS INTEGER) > 10')
    assert core.last_success is None and repair.packet.failure_class == 'type_mismatch'
    response = payload(repair.repair_type_mismatch())
    assert response['generated_candidate_count'] == 0
    assert repair.evidence_calls == 1
    record(record_property, {'case': 'predicate_cast', 'error': core.last_error,
        'class': repair.packet.failure_class, 'response': response,
        'interpretation': 'Zero generated candidates, not proof no LLM repair is possible; bad-value handling needs a declared policy.'})


def test_semantic_plan_name_does_not_imply_general_multi_column_group_repair(tmp_path, record_property):
    specs = [source(tmp_path, 'sales', 'region,amount\nEast,10\nWest,20\n')]
    repair, _ = context(specs, 'Return total amount per region',
        'SELECT region, SUM(amount) AS total FROM sales', required=['region', 'total'])
    response = payload(repair.build_semantic_repair_plan())
    assert response['intent_contract']['aggregate'] == 'sum'
    assert not response['candidate_repairs']
    record(record_property, {'case': 'multi_column_group_plan',
        'required_columns': repair.required_columns, 'response': response,
        'interpretation': 'Intent is recognized, but existing semantic candidate construction is not a general GROUP BY repair.'})


def test_predicate_zero_is_located_without_inventing_replacement_literals(tmp_path, record_property):
    specs = [source(tmp_path, 'orders', 'id,status\n1,paid\n2,pending\n')]
    repair, _ = context(specs, 'Return completed orders', "SELECT id FROM orders WHERE status='completed'")
    response = payload(repair.explain_empty_result(repair.packet.normalized_sql))
    assert response['first_zero_stage'] == 'predicate_1'
    assert response['recommended_change'] == 'change_predicate'
    assert response['generated_candidate_count'] == 0
    record(record_property, {'case': 'zero_predicate', 'class': repair.packet.failure_class,
        'response': response, 'interpretation': 'Whether paid means completed is not established by observing the domain.'})


def test_empty_join_tool_already_contains_join_evidence(tmp_path, record_property):
    specs = [source(tmp_path, 'people', 'id\n1\n2\n'),
             source(tmp_path, 'members', 'person_id\n8\n9\n')]
    repair, _ = context(specs, 'Return matching people',
        'SELECT p.id FROM people p JOIN members m ON p.id=m.person_id')
    response = payload(repair.explain_empty_result(repair.packet.normalized_sql))
    assert response['first_zero_stage'] == 'join_1'
    assert response['join_evidence']
    record(record_property, {'case': 'zero_join', 'class': repair.packet.failure_class,
        'response': response, 'interpretation': 'Do not infer that an empty-result tool cannot inspect joins.'})


def test_binding_tool_already_searches_other_datasources(tmp_path, record_property):
    specs = [source(tmp_path, 'people', 'id,label\n1,A\n2,B\n'),
             source(tmp_path, 'details', 'person_id,display_name\n1,Ada\n2,Grace\n')]
    repair, _ = context(specs, 'Return display names', 'SELECT display_name FROM people')
    response = payload(repair.repair_bindings())
    assert response['semantic_evidence']['searched_all_datasources']
    assert any(item['table'] == 'details' for item in response['semantic_evidence']['evidence'])
    record(record_property, {'case': 'column_provider', 'class': repair.packet.failure_class,
        'searched_all': response['semantic_evidence']['searched_all_datasources'],
        'found_tables': sorted({item['table'] for item in response['semantic_evidence']['evidence']}),
        'candidate_count': response.get('generated_candidate_count', response.get('candidate_count'))})


def test_source_outside_compact_packet_can_be_found_by_existing_semantic_plan(tmp_path, record_property):
    specs = [source(tmp_path, f'decoy_{i}', 'id,name\n1,Other\n2,Nobody\n') for i in range(6)]
    specs.append(source(tmp_path, 'z_archive', 'id,name\n3,Ava\n4,Bob\n'))
    repair, _ = context(specs, 'Return the name Ava', "SELECT name FROM decoy_0 WHERE name='Ava'", required=['name'])
    before = [item['name'] for item in repair.packet.candidate_schema]
    assert 'z_archive' not in before
    assert 'build_semantic_repair_plan' not in repair.allowed_tools
    # Offline direct invocation measures an existing tool, not a deployed permission change.
    response = payload(repair.build_semantic_repair_plan())
    assert any(item['table'] == 'z_archive' for item in response['evidence'])
    record(record_property, {'case': 'compact_source_omission', 'packet_tables': before,
        'allowed': repair.allowed_tools,
        'global_tool_found_tables': sorted({item['table'] for item in response['evidence']}),
        'interpretation': 'Potential cross-type fallback to an existing tool, not a missing implementation.'})


def test_join_verifier_reports_fanout_but_overlap_is_not_semantic_proof(tmp_path, record_property):
    specs = [source(tmp_path, 'people', 'id\n1\n2\n3\n'),
             source(tmp_path, 'events', 'person_id\n1\n1\n2\n2\n3\n3\n')]
    repair, _ = context(specs, 'Return people once',
        'SELECT p.id FROM people p JOIN events e ON p.id=e.person_id')
    response = payload(repair.verify_join_path('people', 'id', 'events', 'person_id'))
    assert response['support'] == 'high'
    assert response['join_rows'] == 6 and response['fan_out'] == 2
    record(record_property, {'case': 'fanout', 'support': response['support'],
        'join_rows': response['join_rows'], 'fan_out': response['fan_out'],
        'interpretation': 'Existing measurement can support grain diagnosis; high overlap is not permission to deduplicate.'})


def test_successful_empty_query_is_not_accepted_by_current_repair_submission(tmp_path, record_property):
    specs = [source(tmp_path, 'orders', 'id,status\n1,pending\n2,pending\n')]
    repair, _ = context(specs, 'Return paid orders', "SELECT id FROM orders WHERE status='paid'", required=['id'])
    repair.explain_empty_result(repair.packet.normalized_sql)
    response = payload(repair.submit_repair("SELECT id FROM orders WHERE status='paid' AND id > 0",
        'Paid orders may not exist', 'Check the requested source population without broadening status'))
    assert response['success'] is False and response['empty_result'] is True
    record(record_property, {'case': 'legitimate_empty', 'response': response,
        'interpretation': 'An acceptance-policy issue; extra tools cannot create legitimately absent paid orders.'})


def test_default_precompute_can_leave_only_submission_after_inconclusive_type_tool(tmp_path, record_property):
    specs = [source(tmp_path, 'items', 'id,code\n1,unknown\n2,12\n')]
    repair, _ = context(specs, 'Return IDs whose numeric code exceeds 10',
        'SELECT id FROM items WHERE CAST(code AS INTEGER) > 10')

    class StopBeforeSdk(Exception):
        pass

    with patch('tableflow.extraction.agents.repair_agent.RepairToolContext', return_value=repair), \
         patch('tableflow.extraction.agents.repair_agent._load_sdk_symbols', side_effect=StopBeforeSdk), \
         pytest.raises(StopBeforeSdk):
        asyncio.run(ClaudeRepairAgent(ExtractionConfig()).run(question=repair.question,
            datasource_specs=specs, fast_result=repair.fast_result, escalation_reasons=repair.escalation_reasons))
    assert repair.evidence_calls == 1
    assert repair.allowed_tools == ['submit_repair']
    record(record_property, {'case': 'inconclusive_precompute', 'evidence_calls': repair.evidence_calls,
        'remaining_tools': repair.allowed_tools, 'real_model_calls': 0})
