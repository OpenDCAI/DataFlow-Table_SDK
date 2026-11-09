"""Public workspace admission and model-surface contracts; no provider calls."""
import json
import asyncio
import os
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from jsonschema import Draft202012Validator
from openpyxl import Workbook

from tableflow.processing import ProcessingClaudeSDKConfig, ProcessingTask, OutputArtifactContract
from tableflow.processing.agents import swe_controller as controller
from tableflow.processing.runtime.swe_workspace import WorkspaceOwner, WorkspaceRequestError
from tableflow.processing.runtime.workbook_contract import WORKBOOK_PARAMETER_CONTRACTS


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


def test_default_surface_uses_shared_policy_and_hides_all_fresh_queries(tmp_path):
    expected = Path(os.getenv('TABLEFLOW_TEST_SDK_SOURCE_ROOT',
        str(Path(__file__).resolve().parents[2] / 'src'))).resolve()
    assert Path(controller.__file__).resolve().parents[3] == expected
    system, tools = surface(tmp_path)
    assert system == controller.SYSTEM
    assert 'requests' not in tools['table_observe']['parameters']['properties']
    assert 'observe' not in tools['run_python']['parameters']['properties']
    assert tools['table_help']['parameters']['properties']['topic']['enum'] == ['native', 'environment']
    assert 'read_facts' not in json.dumps(tools)
    assert '"const": "observe"' not in json.dumps(tools)
    assert 'readback' in tools['run_python']['parameters']['properties']
    assert 'cursor' in tools['table_observe']['parameters']['required']


def test_native_object_contracts_remain_on_the_default_surface(tmp_path):
    system, tools = surface(tmp_path)
    native = tools['table_native']
    methods = set(native['parameters']['properties']['operations']['items']
                  ['properties']['method']['enum'])
    expected = set(WORKBOOK_PARAMETER_CONTRACTS) - {'open','close','read_facts','observe'} | {'calculate'}
    assert methods == expected
    for method in ('pivot','chart','update_chart','chart_info','filter','format',
                   'format_info','objects','edit_axis','copy_range','add_sheet'):
        assert method in native['description']
    arguments = native['parameters']['properties']['operations']['items']['properties']['arguments']
    assert 'aggregate=sum/count/average/min/max' in arguments['properties']['values']['description']
    assert native['parameters']['properties']['read_state']['enum'] == ['saved','live']
    assert 'Use table_native for Excel objects' in system
    assert 'Read-only calls leave the saved file unchanged' in native['description']
    assert 'calculate refreshes formula results' in native['description']


def test_matrix_first_policy_keeps_python_and_readback_boundaries(tmp_path):
    for enabled in (False, True):
        folder = tmp_path / str(enabled)
        folder.mkdir()
        system, tools = surface(folder, enabled)
        assert 'Start structural inspection with view_xlsx' in system
        assert 'view_xlsx for workbook inputs' in system
        assert 'Use run_python for other table formats, computation, batch reads' in system
        assert 'formula editing and cell edits' in system
        readback = tools['run_python']['parameters']['properties']['readback']['description']
        assert 'read from saved output after execution' in readback
        assert 'stale or missing' in readback and 'Typed-empty caches are ambiguous' in readback
        assert 'Python remains available for unsupported operations' not in system
        assert 'semantic verdict' not in tools['submit']['description']
        assert 'check the contents against the task before submitting' in tools['submit']['description']
        assert 'state at that operation' in tools['table_native']['description']
        assert tools['table_native']['parameters']['properties']['read_state']['enum'] == ['saved','live']
        limit = tools['table_observe']['parameters']['properties']['limit']
        assert limit['minimum'] == 1 and limit['maximum'] == controller.STDOUT_WINDOW_CHARS == 10_000
        assert '30000' not in limit['description']


def test_exit_guard_preserves_normal_factory_and_other_asyncio_methods():
    loop = Mock()
    backend = SimpleNamespace(new_event_loop=Mock(return_value=loop), set_event_loop=Mock())
    proxy = controller._ExitAsyncioProxy(backend)
    assert proxy.new_event_loop() is loop
    assert proxy.set_event_loop is backend.set_event_loop
    loop.close.assert_not_called()
    backend.new_event_loop.side_effect = ValueError('local loop unavailable')
    with pytest.raises(ValueError, match='local loop unavailable'):
        proxy.new_event_loop()


def test_exit_guard_bounds_blocked_constructor_and_closes_late_loop(capfd):
    release = threading.Event()
    closed = threading.Event()
    loop = Mock()
    loop.close.side_effect = closed.set
    def factory():
        release.wait()
        return loop
    proxy = controller._ExitAsyncioProxy(SimpleNamespace(new_event_loop=factory), timeout=0.02)
    try:
        with pytest.raises(RuntimeError, match='construction timed out'):
            proxy.new_event_loop()
        assert 'Async cleanup was not completed' in capfd.readouterr().err
    finally:
        release.set()
    assert closed.wait(2), 'Late exit loop must not leak'


@pytest.mark.skipif(controller.os.name != 'nt', reason='Windows loopback exit guard')
def test_exit_guard_is_idempotent_and_does_not_patch_global_asyncio():
    import importlib
    factory = asyncio.new_event_loop
    controller._install_litellm_exit_guard()
    cleanup = importlib.import_module('litellm.llms.custom_httpx.async_client_cleanup')
    first = cleanup.asyncio
    controller._install_litellm_exit_guard()
    assert cleanup.asyncio is first
    assert isinstance(first, controller._ExitAsyncioProxy)
    assert asyncio.new_event_loop is factory


@pytest.mark.parametrize('blocked', [False, True])
def test_upstream_exit_hook_returns_in_an_actual_process(blocked):
    # Exercise LiteLLM's real atexit wrapper, not merely the proxy method.
    # Stub only the local loop/client cleanup: no provider or Excel is called.
    child = '''
import threading
from types import SimpleNamespace
from tableflow.processing.agents import swe_controller as controller
from litellm.llms.custom_httpx import async_client_cleanup as cleanup
class LocalLoop:
    def run_until_complete(self, coroutine):
        try:
            coroutine.send(None)
        except StopIteration:
            pass
        else:
            raise AssertionError('Unexpected async work in offline exit probe')
    def close(self):
        print('loop-closed', flush=True)
def factory():
    if BLOCKED:
        threading.Event().wait()
    return LocalLoop()
async def close_clients():
    print('cleanup-ran', flush=True)
cleanup.asyncio = controller._ExitAsyncioProxy(
    SimpleNamespace(new_event_loop=factory, set_event_loop=lambda loop: None), timeout=0.05)
cleanup.close_litellm_async_clients = close_clients
cleanup.register_async_client_cleanup()
print('body-finished', flush=True)
'''.replace('BLOCKED', str(blocked))
    result = subprocess.run([sys.executable, '-c', child], capture_output=True,
                            text=True, timeout=30, env={**os.environ, 'DF_PROCESSING_ALLOW_PAID': '0'})
    assert result.returncode == 0, result.stderr
    assert 'body-finished' in result.stdout
    if blocked:
        assert 'Async cleanup was not completed' in result.stderr
        assert 'cleanup-ran' not in result.stdout
    else:
        assert 'cleanup-ran' in result.stdout and 'loop-closed' in result.stdout
        assert 'Async cleanup was not completed' not in result.stderr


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
        path = obj.private / 'example.log'; path.write_text('中文' * 20000, encoding='utf8')
        obj._logs['log_example'] = path
        page = obj.observe(cursor='log_example:0')
        text = page['text']
        while page.get('next_cursor'):
            page = obj.observe(cursor=page['next_cursor'])
            text += page['text']
        assert text == '中文' * 20000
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
