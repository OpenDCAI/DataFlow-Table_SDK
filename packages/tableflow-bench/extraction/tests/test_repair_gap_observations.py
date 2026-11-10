"""Observable nonempty mistakes, soft acceptance and postprocessing repair gates."""

import asyncio
import copy
import json
from unittest.mock import patch

import pandas as pd
import pytest

from tableflow.extraction.agents.hybrid_sql_agent import HybridSQLAgent
from tableflow.extraction.config import ExtractionConfig
from tableflow.extraction.core.semantic_observations import inspect_sql_activity, activity_review_reasons
from tableflow.extraction.tools.core_tools import CoreToolContext
from tableflow.extraction.tools.repair_tools import RepairToolContext


@pytest.fixture(autouse=True)
def offline():
    with patch('requests.sessions.Session.request', side_effect=AssertionError('No HTTP in regression tests')):
        yield


def make_result(tmp_path, sql, question, text='name,price\nA,10\nB,5\nC,5\n'):
    file = tmp_path / 'items.csv'
    file.write_text(text, encoding='utf-8')
    specs = [{'name': 'items', 'type': 'csv', 'connection_config': {'file_path': str(file), 'table_name': 'items'}}]
    core = CoreToolContext(question=question, datasource_specs=specs, semantic_observation_mode='review')
    core.execute_sql(sql)
    return specs, core, {'success': core.last_success is not None, 'last_sql': sql,
        'query_result_data': core.last_success, 'error': core.last_error, 'sql_history': core.sql_history}


def payload(response):
    return json.loads(response['content'][0]['text'])


def test_singular_multiple_entities_is_visible_without_sql_failure(tmp_path):
    _, core, result = make_result(tmp_path, 'SELECT name FROM items', 'Find the name of the cheapest item.')
    assert result['success'] and not HybridSQLAgent._rejection_reasons(result, [])
    report = core.sql_history[-1]['result_quality']['semantic_observations']
    assert report['observations'][0]['kind'] == 'singular_extremum_result_shape'
    assert activity_review_reasons(result) == ['semantic_observation_review_required']


@pytest.mark.parametrize('question', ['Return all tied cheapest items.', 'Return each cheapest item.',
    'Return the cheapest items.', 'Return every item.', 'Return the name of the cheapest item, including all ties.'])
def test_plural_and_ties_do_not_impose_single_row(question):
    report = inspect_sql_activity('SELECT name FROM items', {}, question=question,
                                 result_row_count=3, result_rows=[{'name': 'a'}] * 3)
    assert not report['review_required']


def test_explicit_unique_output_duplicates_are_soft_review(tmp_path):
    specs, core, result = make_result(tmp_path, 'SELECT name FROM items', 'Return unique names.',
                                     'name,price\nA,10\nA,20\n')
    assert activity_review_reasons(result)
    context = RepairToolContext(question=core.question, datasource_specs=specs, required_columns=[], fast_result=result,
        escalation_reasons=activity_review_reasons(result), config=ExtractionConfig(repair_policy_mode='adaptive_evidence'))
    assert payload(context.inspect_repair_evidence())['semantic_observations']['review_required']
    fixed = context.submit_repair('SELECT DISTINCT name FROM items', 'The user requests unique output names',
                                 'Apply uniqueness to the requested name rather than source records')
    assert payload(fixed)['success'] and context.core.last_success['row_count'] == 1


@pytest.mark.parametrize('question', ['Return names without distinct filtering.', 'Do not remove duplicates from names.',
                                    'Return the names of unique entities, not unique values.'])
def test_negative_or_ambiguous_uniqueness_does_not_force_deduplication(question):
    report = inspect_sql_activity('SELECT name FROM items', {}, question=question,
                                 result_row_count=2, result_rows=[{'name': 'a'}] * 2)
    assert not report['review_required']


def test_silent_try_cast_loss_is_not_a_success_certificate(tmp_path):
    _, core, result = make_result(tmp_path, 'SELECT SUM(TRY_CAST(price AS DOUBLE)) AS total FROM items',
        'Sum all item prices without silently dropping invalid prices.', 'name,price\nA,10\nB,unknown\n')
    assert result['success']
    report = core.sql_history[-1]['result_quality']['semantic_observations']
    note = next(row for row in report['observations'] if row['kind'] == 'try_cast_value_loss')
    assert note['invalid_nonnull_count'] == 1 and note['invalid_samples'] == ['unknown']
    assert activity_review_reasons(result)


def test_intentional_try_cast_can_be_accepted_with_evidence_not_rewritten(tmp_path):
    question = 'Sum valid numeric prices; ignore malformed strings deliberately.'
    sql = 'SELECT SUM(TRY_CAST(price AS DOUBLE)) AS total FROM items'
    specs, core, result = make_result(tmp_path, sql, question, 'name,price\nA,10\nB,unknown\n')
    context = RepairToolContext(question=question, datasource_specs=specs, required_columns=[], fast_result=result,
        escalation_reasons=activity_review_reasons(result), config=ExtractionConfig(repair_policy_mode='adaptive_evidence'))
    context.inspect_repair_evidence()
    assert payload(context.accept_observed_result('The question explicitly permits ignoring malformed numeric strings.'))['success']
    accepted = context.result_payload()
    assert accepted['last_sql'] == sql and not activity_review_reasons(accepted)


def test_safe_cast_and_cte_shadow_do_not_create_false_evidence():
    samples = {'items': pd.DataFrame({'v': ['10', '20']})}
    assert not inspect_sql_activity('SELECT TRY_CAST(v AS INTEGER) FROM items', samples)['review_required']
    samples['items']['v'] = ['bad', 'other']
    sql = "WITH items AS (SELECT '1' AS v) SELECT TRY_CAST(v AS INTEGER) FROM items"
    assert not inspect_sql_activity(sql, samples)['review_required']


def test_postprocessor_change_reaches_repair_before_return(tmp_path):
    question = 'Return unique names.'
    specs, _, duplicate = make_result(tmp_path, 'SELECT name FROM items', question, 'name,price\nA,10\nA,20\n')
    _, _, good = make_result(tmp_path, 'SELECT DISTINCT name FROM items', question, 'name,price\nA,10\nA,20\n')
    class Fast:
        def run(self, **kwargs):
            return copy.deepcopy(good)
    class Repair:
        supports_evidence_repair = True
        calls = 0
        async def run(self, **kwargs):
            self.calls += 1
            return copy.deepcopy(good)
    calls = []
    async def postprocess(self, result, *args):
        calls.append(result['last_sql'])
        return copy.deepcopy(duplicate if len(calls) == 1 else result)
    repair = Repair()
    agent = HybridSQLAgent(ExtractionConfig(repair_policy_mode='adaptive_evidence'), fast_agent=Fast(), repair_agent=repair)
    with patch.object(HybridSQLAgent, '_finalize_precision_guard', new=postprocess):
        result = asyncio.run(agent.run(question=question, datasource_specs=specs))
    assert repair.calls == 1 and len(calls) == 2
    assert result['hybrid_metrics']['escalated'] and result['query_result_data']['row_count'] == 1


def test_repair_postprocessor_cannot_bypass_hard_contract_or_recurse(tmp_path):
    question = 'Return names.'
    specs, _, duplicate = make_result(tmp_path, 'SELECT name FROM items', question, 'name,price\nA,10\nA,20\n')
    _, _, good = make_result(tmp_path, 'SELECT DISTINCT name FROM items', question, 'name,price\nA,10\nA,20\n')
    class Fast:
        def run(self, **kwargs):
            return {'success': False, 'error': 'invalid SQL', 'query_result_data': None}
    class Repair:
        supports_evidence_repair = True
        calls = 0
        async def run(self, **kwargs):
            self.calls += 1
            return copy.deepcopy(good)
    async def postprocess(self, result, *args):
        return copy.deepcopy(duplicate) if result.get('success') else result
    from tableflow.extraction.core.output_contract import output_contract_documentation, normalize_output_contract
    docs = output_contract_documentation('', normalize_output_contract({'unique': [['name']]}))
    repair = Repair()
    agent = HybridSQLAgent(ExtractionConfig(repair_policy_mode='adaptive_evidence'), fast_agent=Fast(), repair_agent=repair)
    with patch.object(HybridSQLAgent, '_finalize_precision_guard', new=postprocess):
        result = asyncio.run(agent.run(question=question, datasource_specs=specs, semantic_context=docs))
    assert repair.calls == 1 and not result['success']
    assert 'public_output_contract_violated' in result['hybrid_metrics']['repair_rejection_reasons']
