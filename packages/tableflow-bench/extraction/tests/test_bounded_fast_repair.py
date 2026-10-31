"""One error-grounded fast repair avoids unnecessary SDK investigation."""

import asyncio
import json
from unittest.mock import patch

import pytest

from tableflow.extraction.agents.hybrid_sql_agent import HybridSQLAgent
from tableflow.extraction.agents.openai_sql_agent import OpenAISQLAgent
from tableflow.extraction.config import ExtractionConfig


def response(sql, **extra):
    return {'content': json.dumps({'sql': sql, **extra}),
            'usage': {'input_tokens': 10, 'output_tokens': 5, 'usage_known': True}}


@pytest.fixture(autouse=True)
def offline():
    with patch('requests.sessions.Session.request', side_effect=AssertionError('Network forbidden')):
        yield


def test_adaptive_fast_phase_retries_a_binding_error_once_then_returns_actual_data(tmp_path):
    file = tmp_path / 'orders.csv'
    file.write_text('customer_id,amount\n1,10\n2,20\n')
    specs = [{'type': 'csv', 'connection_config': {'file_path': str(file), 'table_name': 'orders'}}]
    agent = HybridSQLAgent(ExtractionConfig(fast_candidate_mode='adaptive'))
    assert agent.fast_agent.config.max_turns == 2
    replies = [response('SELECT nonexistent_id AS id, amount FROM orders',
                         alternative_sql='SELECT missing_id AS id, amount FROM orders',
                         candidate_rationale='Same requested records through another construction.'),
               response('SELECT customer_id AS id, amount FROM orders')]
    with patch.object(OpenAISQLAgent, '_chat', side_effect=replies) as chat, \
            patch.object(agent.repair_agent, 'run', side_effect=AssertionError('Unnecessary SDK repair')):
        result = asyncio.run(agent.run(question='Return order id and amount.', datasource_specs=specs,
                                       required_columns=['id', 'amount']))
    assert result['success']
    assert result['query_result_data']['data'] == [{'id': 1, 'amount': 10}, {'id': 2, 'amount': 20}]
    assert chat.call_count == 2
    feedback = chat.call_args.args[0][-1]['content']
    assert 'nonexistent_id' in feedback
    assert 'do not generate alternative_sql' in feedback
    assert result['llm_input_tokens'] == 20


def test_default_hybrid_retains_one_fast_attempt():
    assert HybridSQLAgent(ExtractionConfig()).fast_agent.config.max_turns == 1


def test_no_extra_review_after_successful_fast_repair(tmp_path):
    file = tmp_path / 'orders.csv'
    file.write_text('amount,active\n10,1\n20,0\n')
    agent = OpenAISQLAgent(ExtractionConfig(max_turns=2, fast_candidate_mode='adaptive'))
    with patch.object(agent, '_chat', side_effect=[response('SELECT missing FROM orders'),
        response('SELECT SUM(CASE WHEN active=1 THEN amount ELSE 0 END) AS total FROM orders')]) as chat:
        result = agent.run(question='Return the total active amount.',
            semantic_context='Include amounts for active orders only and return the total amount.',
            datasource_specs=[{'type': 'csv', 'connection_config': {'file_path': str(file), 'table_name': 'orders'}}],
            required_columns=['total'])
    assert result['success'] and chat.call_count == 2
    assert result['candidate_selection_history'] == []
