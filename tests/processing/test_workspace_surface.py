"""Public workspace admission and model-surface contracts; no provider calls."""
import json
from pathlib import Path
from unittest.mock import Mock

import pytest
from jsonschema import Draft202012Validator
from openpyxl import Workbook

from tableflow.processing import ProcessingClaudeSDKConfig, ProcessingTask, OutputArtifactContract
from tableflow.processing.agents import swe_controller as controller
from tableflow.processing.runtime.swe_workspace import WorkspaceOwner, WorkspaceRequestError


def owner(tmp_path, enabled=False):
    source = tmp_path / 'book.xlsx'
    Workbook().save(source)
    task = ProcessingTask('Edit this workbook.', [source], tmp_path / 'delivered',
        output_artifact_contract=OutputArtifactContract('workbook', ('result.xlsx',)))
    result = WorkspaceOwner(task, tmp_path / 'owner', precise_queries=enabled)
    result.native_available = True  # Schema test only; no Excel operation.
    return result


def surface(tmp_path, enabled=False):
    obj = owner(tmp_path, enabled)
    try:
        config = controller.make_config(obj, ProcessingClaudeSDKConfig(swe_precise_queries=enabled))
        return config.templates.system_template, {t['function']['name']: t['function'] for t in config.tools.tools}
    finally:
        obj.close()


def test_default_surface_preserves_frozen_prompt_and_hides_all_fresh_queries(tmp_path):
    assert Path(controller.__file__).resolve().parents[3] == Path(__file__).resolve().parents[2] / 'src'
    system, tools = surface(tmp_path)
    assert system == controller.SYSTEM
    assert 'requests' not in tools['table_observe']['parameters']['properties']
    assert 'observe' not in tools['run_python']['parameters']['properties']
    assert tools['table_help']['parameters']['properties']['topic']['enum'] == ['native', 'environment']
    assert 'read_facts' not in json.dumps(tools)
    assert '"const": "observe"' not in json.dumps(tools)
    assert 'readback' in tools['run_python']['parameters']['properties']
    assert 'cursor' in tools['table_observe']['parameters']['required']


def test_enabled_surface_and_default_can_coexist_without_global_mutation(tmp_path):
    original = json.dumps(controller.TOOL_SPEC)
    enabled = tmp_path / 'on'; enabled.mkdir()
    disabled = tmp_path / 'off'; disabled.mkdir()
    system, tools = surface(enabled, True)
    assert 'table_help(topic="query"' in system
    assert 'observe' in tools['run_python']['parameters']['properties']
    assert 'query' in tools['table_help']['parameters']['properties']['topic']['enum']
    assert 'read_facts' in json.dumps(tools['table_native'])
    validator = Draft202012Validator(tools['table_observe']['parameters'])
    validator.validate({'requests': [{'kind': 'cells', 'path': 'input/book.xlsx', 'sheet': 'Sheet', 'cells': ['A1']}]})
    validator.validate({'cursor': 'log_abc:0'})
    for invalid in ({}, {'requests': [], 'cursor': 'log_abc:0'}, {'requests': [{'kind': 'cells'}]}):
        assert list(validator.iter_errors(invalid))
    assert surface(disabled)[0] == controller.SYSTEM
    assert json.dumps(controller.TOOL_SPEC) == original


def test_disabled_runtime_rejects_queries_before_code_or_excel(tmp_path, monkeypatch):
    obj = owner(tmp_path)
    try:
        execute = Mock(side_effect=AssertionError('Execution must not start'))
        monkeypatch.setattr(obj, '_sdk', execute)
        with pytest.raises(WorkspaceRequestError):
            obj.observe(requests=[{'kind': 'cells', 'path': 'input/book.xlsx', 'cells': ['A1']}])
        with pytest.raises(WorkspaceRequestError):
            obj.run_python(code='print(1)', observe=[{'kind': 'cells', 'path': 'output/result.xlsx', 'cells': ['A1']}])
        with pytest.raises(WorkspaceRequestError):
            obj.help('query')
        with pytest.raises(WorkspaceRequestError):
            obj.help('native', 'read_facts')
        obj._execute_native_operations = execute
        response = obj.dispatch('table_native', {'source': 'input/book.xlsx', 'output': 'work/result.xlsx',
            'operations': [{'method': 'read_facts', 'arguments': {'sheet': 'Sheet', 'address': 'A1'}}]})
        assert response['status'] == 'rejected'
        assert execute.call_count == 0
    finally:
        obj.close()


def test_continuation_survives_query_hiding(tmp_path):
    obj = owner(tmp_path)
    try:
        path = obj.private / 'example.log'; path.write_text('中文' * 6000, encoding='utf8')
        obj._logs['log_example'] = path
        first = obj.observe(cursor='log_example:0')
        second = obj.observe(cursor=first['next_cursor'])
        assert first['text'] + second['text'] == '中文' * 6000
    finally:
        obj.close()


def test_one_switch_environment_and_validation(monkeypatch):
    monkeypatch.setenv('DF_PROCESSING_PRECISE_QUERIES', '1')
    assert ProcessingClaudeSDKConfig().swe_precise_queries is True
    assert ProcessingClaudeSDKConfig(swe_precise_queries=False).swe_precise_queries is False
    monkeypatch.setenv('DF_PROCESSING_PRECISE_QUERIES', '0')
    assert ProcessingClaudeSDKConfig().swe_precise_queries is False
    monkeypatch.setenv('DF_PROCESSING_PRECISE_QUERIES', 'typo')
    with pytest.raises(ValueError):
        ProcessingClaudeSDKConfig()


def test_checkpoint_binds_query_setting(tmp_path):
    source = tmp_path / 'data.csv'; source.write_text('x\n1\n', encoding='utf8')
    task = ProcessingTask('Copy.', [source], tmp_path / 'output')
    off = controller.continuation_binding(task, ProcessingClaudeSDKConfig(swe_precise_queries=False))
    on = controller.continuation_binding(task, ProcessingClaudeSDKConfig(swe_precise_queries=True))
    assert off != on


def test_actual_public_entry_executes_and_explicitly_submits(tmp_path):
    source = tmp_path / 'data.csv'; source.write_text('x\n1\n', encoding='utf8')
    config = ProcessingClaudeSDKConfig(output_root=tmp_path / 'runs', swe_native_excel=False,
        swe_offline_actions=[
            {'tool': 'run_python', 'arguments': {'code': 'from pathlib import Path\nPath("output/result.csv").write_text("x\\n2\\n")'}},
            {'tool': 'submit', 'arguments': {'paths': ['output/result.csv']}},
        ])
    from tableflow.processing import ProcessingClaudeSDKEntry
    result = ProcessingClaudeSDKEntry(config).run_task(ProcessingTask('Set x to 2.', [source], tmp_path / 'delivered',
        output_artifact_contract=OutputArtifactContract('csv', ('result.csv',))))
    assert result.success and result.task_outcome['submitted']
    assert not result.task_outcome['recovered_submission']
    assert Path(result.selected_artifacts[0]).read_text() == 'x\n2\n'
    assert source.read_text() == 'x\n1\n'
