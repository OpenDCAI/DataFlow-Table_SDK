"""Processing uses main's explicit artifact handoff without changing the router."""
import asyncio
from pathlib import Path

import pytest

from tableflow.processing import (
    ProcessingClaudeSDKConfig, ProcessingClaudeSDKEntry, ProcessingTask, OutputArtifactContract,
)
from tableflow.system.stages import run_processing_stage, processing_output_folder
from tableflow.system.stage_tools import _summarize


def offline_config(tmp_path):
    return ProcessingClaudeSDKConfig(output_root=tmp_path / 'private', swe_native_excel=False,
        swe_offline_actions=[{'tool': 'run_python', 'arguments': {'code':
            'from pathlib import Path\n'
            'Path("output/result.csv").write_text("x\\n2\\n")\n'
            'Path("output/draft.csv").write_text("x\\n999\\n")'}},
            {'tool': 'submit', 'arguments': {'paths': ['output/result.csv']}}])


def test_existing_router_receives_only_validated_selected_files(tmp_path, monkeypatch):
    from tableflow.processing import entry
    source = tmp_path / 'source.csv'; source.write_text('x\n1\n')
    monkeypatch.setattr(entry, 'ProcessingClaudeSDKConfig', lambda: offline_config(tmp_path))
    context = {'work_dir': str(tmp_path / 'session')}
    result = asyncio.run(run_processing_stage(
        {'task_objective': 'Set x to 2.', 'input_paths': [str(source)]}, context))
    assert result['success']
    assert 'selected_attempt' not in result
    folder = processing_output_folder(result)
    assert str(folder) == context['processed_folder']
    assert [p.name for p in folder.iterdir()] == ['result.csv']
    assert (folder / 'result.csv').read_text() == 'x\n2\n'
    assert source.read_text() == 'x\n1\n'
    assert Path(result['selected_artifacts'][0]).read_bytes() == (folder / 'result.csv').read_bytes()
    assert result['artifact_delivery']['status'] == 'delivered'
    summary = _summarize('processing', result)
    assert summary['processed_folder'] == result['selected_output_dir']
    assert summary['artifacts'] == result['selected_artifacts']
    assert not list(folder.parent.glob('.processing-delivery-*'))


def test_direct_task_does_not_add_router_attempt_fields(tmp_path):
    task = ProcessingTask('Edit.', [], tmp_path / 'public')
    result = ProcessingClaudeSDKEntry(offline_config(tmp_path)).run_task(task)
    assert result.success
    assert 'selected_attempt' not in result.to_dict()
    assert 'router_compatibility' not in result.artifact_delivery


@pytest.mark.parametrize('name', ['../outside.csv', 'folder/result.csv', ''])
def test_output_contract_validates_basename(tmp_path, name):
    with pytest.raises(ValueError, match='basenames'):
        OutputArtifactContract(required_names=(name,))


def test_main_stage_preserves_context_contracts_and_model_selection(tmp_path, monkeypatch):
    from tableflow import processing
    from tableflow.system.artifacts import publish
    from openpyxl import Workbook
    Workbook().save(tmp_path / 'extracted.xlsx')
    observed = {}

    class Entry:
        def __init__(self):
            self.config = offline_config(tmp_path)

        def run_task(self, task):
            observed.update(task=task, config=self.config)
            # This is an input-wiring check; no model or artifact is generated.
            return type('Result', (), {'to_dict': lambda self: {'success': False}})()

    monkeypatch.setattr(processing, 'ProcessingClaudeSDKEntry', Entry)
    caller_contract = {'kind': 'workbook', 'required_names': ['result.xlsx']}
    preservation = {'caller_marker': 'preserve original workbook content'}
    context = {'work_dir': str(tmp_path / 'session'), 'extracted_artifact': str(tmp_path / 'extracted.xlsx'),
        'original_question': 'Keep the EUR units and the audit sheet.',
        'semantic_context': 'Costs are denominated in EUR.', 'model_name': 'caller-model',
        'global_inputs': {'output_artifact_contract': caller_contract, 'workbook_task_contract': preservation}}
    publish(context, stage='extraction', kind='table', path=str(tmp_path / 'extracted.xlsx'))
    result = asyncio.run(run_processing_stage({'task_objective': 'Update costs.'}, context))
    assert not result['success']
    task = observed['task']
    assert task.input_paths == [tmp_path / 'extracted.xlsx']
    assert context['original_question'] in task.task_objective
    assert context['semantic_context'] in task.task_objective
    assert task.output_artifact_contract.required_names == ('result.xlsx',)
    assert task.workbook_task_contract == preservation
    assert task.workbook_task_contract is not preservation
    assert observed['config'].model_name == 'caller-model'
