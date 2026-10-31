"""Offline evidence for the scoped claims in the Extraction paper section."""

import asyncio
import json
from unittest.mock import AsyncMock, patch

import pandas as pd
import pytest

from tableflow.extraction import ExtractionEntry
from tableflow.extraction.agents.hybrid_sql_agent import HybridSQLAgent
from tableflow.extraction.agents.openai_sql_agent import OpenAISQLAgent
from tableflow.extraction.config import ExtractionConfig
from tableflow.extraction.tools.core_tools import CoreToolContext
from tableflow.system.stages import extraction_result_to_csv, run_extraction_stage


@pytest.fixture(autouse=True)
def no_network():
    with patch('requests.sessions.Session.request', side_effect=AssertionError('No paid I/O')):
        yield


@pytest.fixture
def source(tmp_path):
    path = tmp_path / 'items.csv'
    path.write_text('id,label\n' + ''.join(f'{i},item{i}\n' for i in range(12)), encoding='utf-8')
    return {'name': 'items', 'type': 'csv', 'connection_config': {
        'file_path': str(path), 'table_name': 'items'}}


def completion(sql):
    return {'content': json.dumps({'sql': sql}), 'usage': {'input_tokens': 1, 'output_tokens': 1}}


def make_entry(tmp_path, **kwargs):
    return ExtractionEntry(base_savedir=str(tmp_path / 'out'), pipeline_mode='hybrid',
        fast_api_base='http://offline.invalid', fast_api_key='unused', **kwargs)


def test_model_preview_is_separate_from_full_result(source):
    ctx = CoreToolContext(question='List items', datasource_specs=[source], required_columns=[], preview_rows=3)
    reply = ctx.execute_sql('SELECT id, label FROM items ORDER BY id')
    payload = json.loads(reply['content'][0]['text'])
    assert len(payload['preview']) == 3
    assert payload['row_count'] == 12
    assert len(ctx.last_success['data']) == 12


def test_sdk_context_reaches_generation_and_full_table_survives_export(source, tmp_path):
    entry = make_entry(tmp_path)
    with patch.object(OpenAISQLAgent, '_chat', return_value=completion(
            'SELECT id, label FROM items ORDER BY id')) as chat:
        result = entry.extract(question='List items', datasource_specs=[source],
            semantic_context='CALLER_BUSINESS_DEFINITION', required_columns=['id', 'label'])
    assert result['success'] and len(result['query_result_data']['data']) == 12
    assert 'CALLER_BUSINESS_DEFINITION' in str(chat.call_args)
    output = extraction_result_to_csv(result, tmp_path / 'published')
    assert pd.read_csv(output).shape == (12, 2)
    assert chat.call_count == 1


def test_contract_rejection_preserves_candidate_without_automatic_retry(source, tmp_path):
    entry = make_entry(tmp_path)
    with patch.object(OpenAISQLAgent, '_chat', return_value=completion(
            'SELECT 1 AS id, label FROM items')) as chat:
        result = entry.extract(question='List items', datasource_specs=[source],
            output_contract={'unique': [['id']], 'not_null': ['id']})
    assert chat.call_count == 1
    assert result['success'] is False
    assert result['output_contract_validation']['status'] == 'violated'
    assert len(result['query_result_data']['data']) == 12
    assert {row['id'] for row in result['query_result_data']['data']} == {1}


@pytest.mark.parametrize('supports_evidence', [False, True])
def test_rejected_fast_attempt_passes_original_question_and_evidence_to_repair(source, supports_evidence):
    fast = {'success': False, 'last_sql': 'SELECT absent FROM items',
            'error': 'Missing column', 'query_result_data': None, 'sql_history': []}
    repaired = {'success': True, 'last_sql': 'SELECT id FROM items',
                'query_result_data': {'data': [{'id': 0}], 'columns': ['id'], 'row_count': 1}}
    repair = type('Repair', (), {'supports_evidence_repair': supports_evidence})()
    repair.run = AsyncMock(return_value=repaired)
    agent = HybridSQLAgent(ExtractionConfig(), fast_agent=type('Fast', (), {
        'run': lambda self, **kwargs: fast})(), repair_agent=repair, image_agent=object())
    result = asyncio.run(agent.run(question='ORIGINAL_QUESTION', datasource_specs=[source],
        required_columns=['id'], semantic_context='BUSINESS_CONTEXT'))
    args = repair.run.call_args.kwargs
    assert args['question'] == 'ORIGINAL_QUESTION'
    assert args['semantic_context'] == 'BUSINESS_CONTEXT'
    assert args['repair_context']['previous_sql'] == fast['last_sql']
    assert args['repair_context']['execution_error'] == 'Missing column'
    assert result['success'] and result['hybrid_metrics']['selected_phase'] == 'repair'


def test_image_branch_does_not_invoke_fast_sql_agent():
    image = type('Image', (), {})()
    image.run = AsyncMock(return_value={'success': True, 'structured_table': {'cells': []}})
    fast = type('Fast', (), {'run': lambda self, **kwargs: pytest.fail('No SQL for image branch')})()
    agent = HybridSQLAgent(ExtractionConfig(), fast_agent=fast, repair_agent=object(), image_agent=image)
    result = asyncio.run(agent.run(question='Read image', datasource_specs=[{'type': 'image'}]))
    assert result['success'] and result['hybrid_metrics']['selected_phase'] == 'image'
    image.run.assert_awaited_once()


def test_stage_publishes_real_sql_result_without_changing_original_request(source, tmp_path):
    original = ExtractionEntry
    created = []

    def entry_factory(**kwargs):
        created.append(kwargs)
        return original(**kwargs, pipeline_mode='hybrid', fast_model_name='offline',
            fast_api_base='http://offline.invalid', fast_api_key='unused')

    with patch('tableflow.extraction.ExtractionEntry', side_effect=entry_factory), \
         patch.object(OpenAISQLAgent, '_chat', return_value=completion('SELECT id, label FROM items')) as chat:
        result = asyncio.run(run_extraction_stage({'question': 'List items',
            'datasource_specs': [source], 'required_columns': ['id', 'label']},
            {'work_dir': str(tmp_path / 'stage'), 'model_name': 'offline'}))
    assert result['success']
    assert pd.read_csv(result['extracted_csv']).shape == (12, 2)
    assert 'List items' in str(chat.call_args)
    assert len(created) == 1


def test_stage_export_failure_is_not_a_successful_publication(source, tmp_path):
    entry = type('Entry', (), {'extract': lambda self, **kwargs: {'success': True,
        'query_result_data': {'columns': ['id'], 'data': [{'id': 1}], 'row_count': 1}}})()
    with patch('tableflow.extraction.ExtractionEntry', return_value=entry), \
         patch('tableflow.system.stages.extraction_result_to_csv', side_effect=OSError('Disk full')):
        result = asyncio.run(run_extraction_stage({'question': 'List items', 'datasource_specs': [source]},
            {'work_dir': str(tmp_path / 'stage')}))
    assert not result['success'] and result['extraction_success']
    assert result['error_type'] == 'artifact_publication_failed'
    assert result['publication']['status'] == 'failed'
    assert 'extracted_csv' not in result
