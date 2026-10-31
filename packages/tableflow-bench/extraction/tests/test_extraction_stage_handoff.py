"""Stage wiring and publication checks without paid model or vision calls."""

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, patch

import openpyxl
import pandas as pd
import pytest

from tableflow.extraction import ExtractionEntry
from tableflow.extraction.agents.hybrid_sql_agent import HybridSQLAgent
from tableflow.extraction.agents.openai_sql_agent import OpenAISQLAgent
from tableflow.extraction.config import ExtractionConfig
from tableflow.system.registry import StageRegistry
from tableflow.system.stage_tools import _summarize, build_stage_server
from tableflow.system.stages import EXTRACTION_STAGE, _visualization_source, run_extraction_stage, run_processing_stage


@pytest.fixture(autouse=True)
def offline():
    with patch('requests.sessions.Session.request', side_effect=AssertionError('No network')):
        yield


@pytest.fixture
def source(tmp_path):
    path = tmp_path / 'customers.csv'
    path.write_text('id,name\n1,A\n1,B\n', encoding='utf-8')
    return {'name': 'customers', 'type': 'csv', 'connection_config': {
        'file_path': str(path), 'table_name': 'customers'}}


@pytest.mark.parametrize('mode', ['enforce', 'observe'])
def test_stage_forwards_explicit_context_contract_and_model_with_real_sdk(tmp_path, source, mode, record_property):
    original = ExtractionEntry
    configs = []

    def factory(**kwargs):
        entry = original(**kwargs, fast_api_base='http://offline.invalid', fast_api_key='unused')
        configs.append(entry.config)
        return entry

    context = {'work_dir': str(tmp_path / 'stage'), 'model_name': 'sdk-model',
               'extracted_csv': 'OLD.csv', 'extracted_artifact': 'OLD.xlsx'}
    inputs = {'question': 'List every customer', 'datasource_specs': [source],
        'semantic_context': 'ORIGINAL BUSINESS DEFINITION', 'required_columns': ['id', 'name'],
        'output_contract': {'unique': [['id']]}, 'output_contract_mode': mode,
        'fast_model_name': 'explicit-fast-model'}
    with patch('tableflow.extraction.ExtractionEntry', side_effect=factory), \
         patch.object(OpenAISQLAgent, '_chat', return_value={
             'content': json.dumps({'sql': 'SELECT id, name FROM customers'}), 'usage': {}}) as chat:
        result = asyncio.run(run_extraction_stage(inputs, context))
    assert chat.call_count == 1
    assert 'ORIGINAL BUSINESS DEFINITION' in str(chat.call_args)
    assert configs[0].model_name == 'sdk-model'
    assert configs[0].fast_model_name == 'explicit-fast-model'
    assert not configs[0].fast_singular_grain and not configs[0].fast_descriptive_binding
    assert result['output_contract_validation']['status'] == 'violated'
    assert result['query_result_data']['row_count'] == 2
    summary = _summarize('extraction', result)
    record_property('evidence', json.dumps({
        'mode': mode, 'generation_calls_mocked': chat.call_count,
        'context_reached_generation': 'ORIGINAL BUSINESS DEFINITION' in str(chat.call_args),
        'sdk_model': configs[0].model_name, 'fast_model': configs[0].fast_model_name,
        'contract': result['output_contract_validation'], 'summary': summary,
        'rows_preserved': result['query_result_data']['data']}, ensure_ascii=False))
    assert summary['output_contract_validation']['status'] == 'violated'
    if mode == 'enforce':
        assert not result['success'] and result['publication']['status'] == 'not_attempted'
        assert 'extracted_csv' not in context and 'extracted_artifact' not in context
    else:
        assert result['success'] and result['publication']['status'] == 'published'
        assert len(pd.read_csv(result['extracted_csv'])) == 2


def test_stage_omitted_options_preserve_legacy_call_shape(tmp_path, source, record_property):
    captured = {}

    class Entry:
        def __init__(self, **kwargs):
            captured['constructor'] = kwargs

        def extract(self, **kwargs):
            captured['extract'] = kwargs
            return {'success': False, 'error': 'Original module error'}

    with patch('tableflow.extraction.ExtractionEntry', Entry):
        result = asyncio.run(run_extraction_stage({'question': 'Original', 'datasource_specs': [source]},
            {'work_dir': str(tmp_path)}))
    assert set(captured['constructor']) == {'model_name', 'base_savedir'}
    assert set(captured['extract']) == {'question', 'datasource_specs', 'required_columns'}
    assert result['error'] == 'Original module error'
    record_property('evidence', json.dumps({'constructor_keys': sorted(captured['constructor']),
        'extract_keys': sorted(captured['extract']), 'error': result['error']}))


def image_result():
    return {'success': True, 'structured_table': {'n_rows': 2, 'n_cols': 2, 'cells': [
        {'row': 0, 'col': 0, 'text': 'Merged header', 'colspan': 2},
        {'row': 1, 'col': 0, 'text': 'A'}, {'row': 1, 'col': 1, 'text': '7'}]}}


@pytest.mark.parametrize('csv_failure', [False, True])
def test_image_only_payload_publishes_real_xlsx_and_uses_only_completed_csv(tmp_path, csv_failure, record_property):
    entry = type('Entry', (), {'extract': lambda self, **kwargs: image_result()})()
    context = {'work_dir': str(tmp_path), 'extracted_csv': 'OLD.csv'}

    def fail_csv(table, path):
        path.write_text('incomplete', encoding='utf-8')
        raise OSError('Simulated CSV failure')

    with patch('tableflow.extraction.ExtractionEntry', return_value=entry):
        if csv_failure:
            with patch('tableflow.core.table_repr.render_csv', side_effect=fail_csv):
                result = asyncio.run(run_extraction_stage({'question': 'Read table',
                    'datasource_specs': [{'type': 'image', 'connection_config': {'file_path': 'image.png'}}]}, context))
        else:
            result = asyncio.run(run_extraction_stage({'question': 'Read table',
                'datasource_specs': [{'type': 'image', 'connection_config': {'file_path': 'image.png'}}]}, context))
    assert result['success'] and result['publication']['status'] == 'published'
    artifact = Path(result['extracted_artifact'])
    assert artifact.suffix == '.xlsx' and artifact.is_file()
    book = openpyxl.load_workbook(artifact)
    assert 'A1:B1' in {str(region) for region in book.active.merged_cells.ranges}
    assert book.active['A1'].value == 'Merged header'
    workbook = {'merged_cells': [str(region) for region in book.active.merged_cells.ranges],
                'rows': list(book.active.values)}
    book.close()
    if csv_failure:
        assert 'extracted_csv' not in result and 'extracted_csv' not in context
        assert not artifact.with_suffix('.csv').exists()
        assert _visualization_source({}, context) == str(artifact)
    else:
        assert Path(result['extracted_csv']).suffix == '.csv'
        assert Path(result['extracted_csv']).is_file()
    summary = _summarize('extraction', result)
    assert summary['extracted_artifact'] == str(artifact)
    record_property('evidence', json.dumps({'csv_failure_injected': csv_failure,
        'summary': summary, 'workbook_read_back': workbook,
        'xlsx_exists': artifact.is_file(), 'csv_exists': artifact.with_suffix('.csv').exists()}, ensure_ascii=False))


@pytest.mark.parametrize('empty_result', [False, True])
def test_missing_or_unwritable_artifact_is_stage_failure_and_clears_stale_paths(tmp_path, source, empty_result, record_property):
    value = {'success': True} if empty_result else {'success': True, 'query_result_data': {
        'columns': ['id'], 'data': [{'id': 1}], 'row_count': 1}}
    entry = type('Entry', (), {'extract': lambda self, **kwargs: value})()
    context = {'work_dir': str(tmp_path), 'extracted_csv': 'OLD.csv', 'extracted_artifact': 'OLD.xlsx'}
    with patch('tableflow.extraction.ExtractionEntry', return_value=entry):
        if empty_result:
            result = asyncio.run(run_extraction_stage({'question': 'Read', 'datasource_specs': [source]}, context))
        else:
            with patch('tableflow.system.stages.extraction_result_to_csv', side_effect=OSError('Disk full')):
                result = asyncio.run(run_extraction_stage({'question': 'Read', 'datasource_specs': [source]}, context))
    assert not result['success'] and result['extraction_success']
    assert 'extracted_csv' not in context and 'extracted_artifact' not in context
    assert _summarize('extraction', result)['error_type'] == 'artifact_publication_failed'
    assert result['publication']['status'] == 'failed'
    record_property('evidence', json.dumps({'missing_payload': empty_result,
        'summary': _summarize('extraction', result),
        'stale_csv_removed': 'extracted_csv' not in context,
        'stale_artifact_removed': 'extracted_artifact' not in context}))


def test_image_agent_receives_business_context_without_sql_generation(record_property):
    image = type('Image', (), {})()
    image.run = AsyncMock(return_value=image_result())
    fast = type('Fast', (), {'run': lambda self, **kwargs: pytest.fail('No SQL for image')})()
    agent = HybridSQLAgent(ExtractionConfig(), fast_agent=fast, repair_agent=object(), image_agent=image)
    asyncio.run(agent.run(question='Original question', datasource_specs=[{'type': 'image'}],
        semantic_context='Caller rules'))
    assert image.run.call_args.kwargs['question'] == 'Original question'
    assert image.run.call_args.kwargs['semantic_context'] == 'Caller rules'
    record_property('evidence', json.dumps({'image_agent_stub_calls': image.run.await_count,
        'received_question': image.run.call_args.kwargs['question'],
        'received_context': image.run.call_args.kwargs['semantic_context'], 'sql_calls': 0}))


def test_optional_fields_are_discoverable_and_invalid_context_does_not_call_entry(tmp_path, source, record_property):
    assert {'semantic_context', 'output_contract', 'output_contract_mode', 'fast_model_name'} <= set(EXTRACTION_STAGE.input_schema)
    context = {'work_dir': str(tmp_path), 'extracted_csv': 'OLD.csv'}
    with patch('tableflow.extraction.ExtractionEntry', side_effect=AssertionError('No constructor')), \
         pytest.raises(ValueError, match='semantic_context'):
        asyncio.run(run_extraction_stage({'question': 'Read', 'datasource_specs': [source],
            'semantic_context': {'not': 'text'}}, context))
    assert 'extracted_csv' not in context
    record_property('evidence', json.dumps({'schema_fields': sorted(EXTRACTION_STAGE.input_schema),
        'invalid_context_rejected_before_entry': True, 'stale_csv_removed': 'extracted_csv' not in context}))


def test_processing_can_consume_primary_xlsx_when_no_csv_was_published(tmp_path, record_property):
    seen = []

    class Entry:
        def run_task(self, task):
            seen.extend(task.input_paths)
            return type('Result', (), {'to_dict': lambda self: {'success': False}})()

    with patch('tableflow.processing.ProcessingClaudeSDKEntry', Entry):
        asyncio.run(run_processing_stage({'task_objective': 'Inspect workbook'},
            {'work_dir': str(tmp_path), 'extracted_artifact': str(tmp_path / 'table.xlsx')}))
    assert seen == [tmp_path / 'table.xlsx']
    record_property('evidence', json.dumps({'processing_entry_stub': True,
        'received_paths': [str(path) for path in seen], 'path_wiring_only_not_processing_accuracy': True}))


def test_mcp_tool_preserves_explicit_inputs_and_reports_publication_failure(tmp_path, source, record_property):
    registered = {}
    seen = {}

    def decorator(name, description, schema):
        def capture(function):
            registered[name] = function
            return function
        return capture

    class Entry:
        def __init__(self, **kwargs):
            pass

        def extract(self, **kwargs):
            seen.update(kwargs)
            return {'success': True, 'query_result_data': {'columns': ['id'], 'data': [], 'row_count': 0}}

    registry = StageRegistry()
    registry.register(EXTRACTION_STAGE)
    context = {'work_dir': str(tmp_path)}
    with patch('claude_agent_sdk.tool', side_effect=decorator), \
         patch('claude_agent_sdk.create_sdk_mcp_server', return_value=object()), \
         patch('tableflow.extraction.ExtractionEntry', Entry), \
         patch('tableflow.system.stages.extraction_result_to_csv', side_effect=OSError('Disk full')):
        build_stage_server(registry, context)
        response = asyncio.run(registered['run_extraction']({'inputs_json': json.dumps({
            'question': 'Original request', 'datasource_specs': [source],
            'semantic_context': 'Original definition', 'output_contract': {'unique': [['id']]},
            'output_contract_mode': 'observe'})}))
    assert seen['semantic_context'] == 'Original definition'
    assert seen['output_contract'] == {'unique': [['id']]}
    assert seen['output_contract_mode'] == 'observe'
    summary = json.loads(response['content'][0]['text'])
    assert not summary['success'] and summary['extraction_success']
    assert summary['publication']['status'] == 'failed'
    assert summary['extracted_artifact'] is None
    assert context['results']['extraction']['error_type'] == 'artifact_publication_failed'
    record_property('evidence', json.dumps({'received_context': seen['semantic_context'],
        'received_contract': seen['output_contract'], 'received_mode': seen['output_contract_mode'],
        'mcp_summary': summary, 'sdk_registration_stub': True}))
