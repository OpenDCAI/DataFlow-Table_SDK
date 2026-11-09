"""Processing adapter preserves caller policy and publishes its accepted files."""
import asyncio
from pathlib import Path
from types import SimpleNamespace

from tableflow.processing import ProcessingClaudeSDKConfig
from tableflow.system import stages
from tableflow.system.stage_tools import _summarize


def test_processing_uses_caller_files_model_and_constraints(tmp_path, monkeypatch):
    import tableflow.processing as processing
    source = tmp_path / 'uploaded.csv'
    source.write_text('x\n1\n')
    delivered = tmp_path / 'published'
    delivered.mkdir()
    final = delivered / 'result.csv'
    final.write_text('x\n2\n')
    policy = ProcessingClaudeSDKConfig(swe_allow_paid=False, swe_native_excel=False)
    seen = {}

    class Entry:
        def __init__(self):
            self.config = policy
        def run_task(self, task):
            seen.update(task=task, config=self.config)
            return SimpleNamespace(to_dict=lambda: {
                'success': True, 'selected_output_dir': str(delivered),
                'selected_artifacts': [str(final)]})

    monkeypatch.setattr(processing, 'ProcessingClaudeSDKEntry', Entry)
    preservation = {'constraints': []}
    context = {'work_dir': str(tmp_path / 'session'), 'model_name': 'caller-model',
               'global_inputs': {'selected_input_paths': [str(source)],
                                 'output_artifact_contract': {
                                     'kind': 'csv', 'required_names': ['result.csv']},
                                 'workbook_task_contract': preservation}}
    result = asyncio.run(stages.run_processing_stage({
        'task_objective': 'Edit the uploaded file.',
        'processing_config': {'swe_allow_paid': True},
        'output_artifact_contract': {'required_names': ['untrusted.csv']}}, context))
    assert result['success']
    assert seen['task'].input_paths == [source]
    assert seen['task'].output_artifact_contract.required_names == ('result.csv',)
    assert seen['task'].workbook_task_contract == preservation
    assert seen['config'].model_name == 'caller-model'
    assert not seen['config'].swe_allow_paid
    assert policy.model_name != 'caller-model'  # no mutation of shared operator config
    assert context['processed_folder'] == str(delivered)


def test_failed_publication_is_not_reported_as_stage_success(tmp_path, monkeypatch):
    import tableflow.processing as processing
    class Entry:
        def __init__(self):
            self.config = ProcessingClaudeSDKConfig(swe_allow_paid=False)
        def run_task(self, task):
            return SimpleNamespace(to_dict=lambda: {
                'success': True, 'selected_output_dir': str(tmp_path / 'missing')})
    monkeypatch.setattr(processing, 'ProcessingClaudeSDKEntry', Entry)
    context = {'work_dir': str(tmp_path)}
    result = asyncio.run(stages.run_processing_stage(
        {'task_objective': 'Edit.', 'input_paths': ['input.csv']}, context))
    assert not result['success'] and result['publication_error']
    assert 'processed_folder' not in context
    summary = _summarize('processing', result)
    assert not summary['success'] and summary['error']
    assert 'run_dir' not in summary and 'selected_attempt' not in summary
