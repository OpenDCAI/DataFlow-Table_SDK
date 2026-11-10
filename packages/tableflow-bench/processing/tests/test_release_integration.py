"""Trusted entry integration and console transport, without provider calls."""
import asyncio
import io
import logging
import json
from pathlib import Path
from dataclasses import replace

import pytest
from rich.console import Console

from tableflow.processing import ProcessingClaudeSDKConfig
from tableflow.system.stages import run_processing_stage
from tableflow.processing.runtime.agent_logging import _RichHandlerWithEmoji


def test_default_configuration_is_operator_owned(monkeypatch, tmp_path):
    monkeypatch.setenv('DF_PROCESSING_ALLOW_PAID', '1')
    monkeypatch.setenv('DF_PROCESSING_SWE_PROVIDER_PROTOCOL', 'openai_responses')
    monkeypatch.setenv('DF_PROCESSING_MAX_TOTAL_CREDITS', '2.5')
    monkeypatch.setenv('DF_PROCESSING_BUDGET_LEDGER', str(tmp_path / 'credits.sqlite'))
    config = ProcessingClaudeSDKConfig()
    assert config.swe_allow_paid is True
    assert config.swe_provider_protocol == 'openai_responses'
    assert config.chat_max_output_tokens == 64000
    assert config.swe_max_total_credits == 2.5
    assert config.swe_budget_ledger == tmp_path / 'credits.sqlite'
    explicit = ProcessingClaudeSDKConfig(swe_allow_paid=False, swe_max_total_credits=1,
                                        swe_provider_protocol='openai_chat')
    assert not explicit.swe_allow_paid and explicit.swe_max_total_credits == 1
    assert explicit.swe_provider_protocol == 'openai_chat'


def test_stage_cannot_obtain_authorization_from_model_inputs(tmp_path, monkeypatch):
    from tableflow.processing import entry
    from tableflow.processing.agents.swe_controller import preflight
    config = ProcessingClaudeSDKConfig(swe_allow_paid=False, swe_offline_actions=None)
    monkeypatch.setattr(entry, 'ProcessingClaudeSDKConfig', lambda: config)
    source = tmp_path / 'input.csv'; source.write_text('x\n1\n')
    with pytest.raises(ValueError, match='explicit swe_allow_paid'):
        asyncio.run(run_processing_stage(
            {'input_paths': [str(source)], 'task_objective': 'Edit.',
             'processing_config': {'swe_allow_paid': True}}, {'work_dir': str(tmp_path / 'session')}))
    with pytest.raises(ValueError, match='campaign ledger'):
        preflight(ProcessingClaudeSDKConfig(swe_allow_paid=True, api_key='test', base_url='https://example.test',
                                            swe_budget_ledger=None, swe_max_total_credits=0))


def test_stage_routes_actual_offline_workspace_and_explicit_submit(tmp_path, monkeypatch):
    from tableflow.processing import entry
    source = tmp_path / "input.csv"
    source.write_text("x\n1\n", encoding="utf8")
    config = ProcessingClaudeSDKConfig(output_root=tmp_path / "private", swe_native_excel=False,
        swe_offline_actions=[
            {"tool": "run_python", "arguments": {"code":
                'from pathlib import Path\nPath("output/result.csv").write_text("x\\n2\\n")'}},
            {"tool": "submit", "arguments": {"paths": ["output/result.csv"]}},
        ])
    monkeypatch.setattr(entry, 'ProcessingClaudeSDKConfig', lambda: config)
    context = {"work_dir": str(tmp_path / "system")}
    result = asyncio.run(run_processing_stage(
        {"input_paths": [str(source)], "task_objective": "Set x to 2."}, context))
    assert result["success"] and result["task_outcome"]["submitted"]
    assert Path(result["selected_artifacts"][0]).read_text() == "x\n2\n"
    assert context["processed_folder"] == result["processed_folder"]
    assert Path(result['selected_output_dir']).is_relative_to(tmp_path / 'system')
    assert 'output' in Path(result['selected_output_dir']).parts
    assert result['artifact_delivery']['status'] == 'delivered'
    sealed = Path(result['artifact_delivery']['sealed_artifacts'][0])
    assert sealed.read_bytes() == Path(result['selected_artifacts'][0]).read_bytes()
    assert source.read_text() == "x\n1\n"


def _offline_config(tmp_path, *, submit=True):
    actions = [{'tool': 'run_python', 'arguments': {'code':
        'from pathlib import Path\n'
        'Path("output/result.csv").write_text("x\\n2\\n")\n'
        'Path("output/draft.csv").write_text("x\\n999\\n")'}}]
    if submit:
        actions.append({'tool': 'submit', 'arguments': {'paths': ['output/result.csv']}})
    return ProcessingClaudeSDKConfig(output_root=tmp_path / 'private', swe_native_excel=False,
                                    swe_allow_paid=False, swe_offline_actions=actions)


def test_unchanged_web_router_and_downstream_receive_only_final_artifacts(tmp_path, monkeypatch):
    pytest.importorskip('fastapi')
    pytest.importorskip('sse_starlette')
    from fastapi.testclient import TestClient
    from webapp.backend import main as web
    from webapp.backend.session import Session, RunState
    from tableflow.processing import entry
    from tableflow.system import system as system_module
    from tableflow.system.stages import run_analysis_stage
    import tableflow.analysis as analysis

    session = Session('test-session', tmp_path / 'session')
    session.uploads_dir.mkdir(parents=True)
    source = session.uploads_dir / 'source.csv'; source.write_text('x\n1\n')
    monkeypatch.setattr(entry, 'ProcessingClaudeSDKConfig', lambda: _offline_config(tmp_path))
    observed = {}

    class OfflineAnalysis:
        def __init__(self, **kwargs):
            pass
        def analyze_folder(self, folder, **kwargs):
            files = list(Path(folder).iterdir())
            assert [p.name for p in files] == ['result.csv']
            assert files[0].read_text() == 'x\n2\n'
            observed['downstream'] = str(folder)
            return {'answer': 'x is now 2.', 'summary': 'Done.'}

    async def offline_router(task, inputs, registry, context, **kwargs):
        # Stub only model/provider decisions; exercise the unchanged public
        # system, actual stage registry, workspace, submit, Web and download.
        context['extracted_csv'] = str(source)
        processing = await registry.get('processing').runner({'task_objective': 'Set x to 2.'}, context)
        assert processing['success']
        answer = await run_analysis_stage({}, context)
        context['results'] = {'processing': processing, 'analysis': answer}
        observed['result'] = processing
        return {'tool_calls': [{'name': 'run_processing'}, {'name': 'run_analysis'}],
                'stage_results': context['results'], 'final_text': 'Done.'}

    monkeypatch.setattr(analysis, 'InsightEntry', OfflineAnalysis)
    monkeypatch.setattr(system_module, 'run_router', offline_router)
    run = RunState('run-test', 'Edit and analyze.')
    asyncio.run(web._run_router(session, run, run.task, {}))
    assert run.done and run.error is None and run.result['final_text'] == 'x is now 2.'
    assert observed['downstream'] == observed['result']['selected_output_dir']
    products = web._artifacts(session)
    assert len(products) == 1 and products[0].rel_path.endswith('/result.csv')
    assert session.conversation_history[-1].artifact_paths == [products[0].rel_path]
    monkeypatch.setattr(web, '_get_session', lambda sid: session)
    with TestClient(web.app) as client:
        response = client.get('/api/sessions/test-session/download', params={'path': products[0].rel_path})
        assert response.status_code == 200
        assert response.content == Path(observed['result']['selected_artifacts'][0]).read_bytes()
    assert source.read_text() == 'x\n1\n'
    result = observed['result']
    stored = json.loads((Path(result['run_dir']) / 'result.json').read_text())
    assert stored['selected_artifacts'] == result['selected_artifacts']
    assert not list(session.work_dir.rglob('.processing-delivery-*'))


def test_recovery_opt_out_never_publishes_unsubmitted_workspace(tmp_path):
    from tableflow.processing import ProcessingClaudeSDKEntry, ProcessingTask
    source = tmp_path / 'source.csv'; source.write_text('x\n1\n')
    task = ProcessingTask('Edit.', [source], tmp_path / 'session')
    config = _offline_config(tmp_path, submit=False)
    config.swe_recover_submission = False
    result = ProcessingClaudeSDKEntry(config).run_task(task)
    assert not result.success and not result.selected_artifacts
    assert not task.output_dir.exists()


@pytest.mark.parametrize('fault', ['hash', 'implicit', 'cleanup', 'collision', 'overlap'])
def test_delivery_rejects_unsafe_or_unconfirmed_results(tmp_path, fault):
    from tableflow.processing import ProcessingTask
    from tableflow.processing.agents.swe_controller import run_swe_task
    from tableflow.processing.entry import _deliver_submission
    task = ProcessingTask('Edit.', [], tmp_path / 'session')
    result = run_swe_task(task, _offline_config(tmp_path))
    assert result.success
    receipt = Path(result.run_dir) / 'private/submission.json'
    if fault == 'hash':
        Path(result.selected_artifacts[0]).write_text('changed')
    elif fault == 'implicit':
        data = json.loads(receipt.read_text()); data['explicit'] = False
        receipt.write_text(json.dumps(data))
    elif fault == 'cleanup':
        result.task_outcome['cleanup_complete'] = False
    elif fault == 'collision':
        target = task.output_dir / 'output' / Path(result.run_dir).name
        target.mkdir(parents=True); (target / 'result.csv').write_text('do not overwrite')
    else:
        task = replace(task, output_dir=Path(result.run_dir))
    with pytest.raises(ValueError):
        _deliver_submission(result, task)
    if fault == 'collision':
        assert (target / 'result.csv').read_text() == 'do not overwrite'


def test_delivery_copy_failure_leaves_no_public_partial_files(tmp_path, monkeypatch):
    from tableflow.processing import ProcessingTask, entry
    from tableflow.processing.agents.swe_controller import run_swe_task
    task = ProcessingTask('Edit.', [], tmp_path / 'session')
    result = run_swe_task(task, _offline_config(tmp_path))
    def fail_copy(*args):
        raise OSError('disk unavailable')
    monkeypatch.setattr(entry.shutil, 'copyfile', fail_copy)
    with pytest.raises(OSError, match='disk unavailable'):
        entry._deliver_submission(result, task)
    assert not list(task.output_dir.rglob('*.*'))
    assert not list(task.output_dir.glob('.processing-delivery-*'))


def test_multiple_submitted_files_and_parallel_tasks_do_not_overwrite(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from tableflow.processing import ProcessingClaudeSDKEntry, ProcessingTask
    def run_one(index):
        config = _offline_config(tmp_path)
        config.swe_offline_actions[-1]['arguments']['paths'] = ['output/result.csv', 'output/draft.csv']
        return ProcessingClaudeSDKEntry(config).run_task(ProcessingTask(str(index), [], tmp_path / 'session'))
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(run_one, (1, 2)))
    assert results[0].selected_output_dir != results[1].selected_output_dir
    for result in results:
        assert result.success and len(result.selected_artifacts) == 2
        assert {Path(p).name for p in result.selected_artifacts} == {'result.csv', 'draft.csv'}
        assert Path(result.selected_artifacts[0]).read_text() == 'x\n2\n'


def test_removed_controller_cannot_be_selected(monkeypatch):
    with pytest.raises(TypeError):
        ProcessingClaudeSDKConfig(processing_controller='standalone')
    monkeypatch.setenv('DF_PROCESSING_CONTROLLER', 'standalone')
    with pytest.raises(ValueError, match='obsolete'):
        ProcessingClaudeSDKConfig()


def test_unverified_recovery_is_not_publicly_delivered(tmp_path):
    from tableflow.processing import ProcessingTask
    from tableflow.processing.entry import _deliver_submission
    from tableflow.processing.runtime.results import ProcessingRunResult
    recovered = tmp_path / 'private' / 'recovered.csv'
    recovered.parent.mkdir(); recovered.write_text('x\n1\n')
    result = ProcessingRunResult('task', str(recovered.parent), True, {}, '',
        selected_artifacts=[str(recovered)], selected_output_dir=str(recovered.parent),
        task_outcome={'recovered_submission': True, 'cleanup_complete': True})
    task = ProcessingTask('Edit.', [], tmp_path / 'session')
    with pytest.raises(ValueError, match='Recovery requires'):
        _deliver_submission(result, task)
    assert not task.output_dir.exists()


@pytest.mark.parametrize('reason', ['call_limit', None, 'agent_exit', 'agent_forfeit', 'format_exhausted'])
def test_automatic_recovery_seals_last_saved_file_without_provider_calls(tmp_path, reason):
    from tableflow.processing import ProcessingTask, OutputArtifactContract
    from tableflow.processing.runtime.swe_workspace import WorkspaceOwner
    from tableflow.processing.agents.swe_controller import recover_submission
    from tableflow.processing.entry import _deliver_submission
    from tableflow.processing.runtime.results import ProcessingRunResult
    task = ProcessingTask('Edit.', [], tmp_path / 'public',
                          output_artifact_contract=OutputArtifactContract(kind='csv'))
    owner = WorkspaceOwner(task, tmp_path / 'private', native_enabled=False)
    try:
        (owner.root / 'output/result.csv').write_text('x\n2\n')
        owner.events = [{'tool': 'run_python', 'result': {'execution': {'ok': False}}}]
    finally:
        owner.close()
    recovery = recover_submission(owner, reason)
    assert recovery['status'] == 'accepted' and recovery['provider_calls'] == 0
    result = ProcessingRunResult('task', str(owner.run_dir), True, {}, '',
        selected_artifacts=owner.submission['paths'], task_outcome={
            'submitted': True, 'cleanup_complete': True, 'explicit_submission': False,
            'recovered_submission': True, 'recovery': recovery,
            'failure': {'code': reason or 'no_submit'}})
    _deliver_submission(result, task)
    assert result.success and Path(result.selected_artifacts[0]).read_text() == 'x\n2\n'
    assert result.artifact_delivery['model_explicitly_submitted'] is False
    assert result.artifact_delivery['recovered_submission'] is True
    assert result.task_outcome['failure']  # Never erase the original stop.


@pytest.mark.parametrize('case', ['missing', 'ambiguous', 'invalid', 'policy', 'unsafe', 'input_changed'])
def test_recovery_refuses_unverifiable_outputs(tmp_path, case):
    import os
    from tableflow.processing import ProcessingTask, OutputArtifactContract
    from tableflow.processing.runtime.swe_workspace import WorkspaceOwner
    from tableflow.processing.agents.swe_controller import recover_submission
    source = tmp_path / 'source.csv'; source.write_text('x\n1\n')
    task = ProcessingTask('Edit.', [source], tmp_path / 'public',
                          output_artifact_contract=OutputArtifactContract(kind='workbook'))
    owner = WorkspaceOwner(task, tmp_path / 'private', native_enabled=False)
    owner.events = [{'tool': 'run_python', 'result': {'execution': {'ok': True}}}]
    try:
        if case != 'missing':
            path = owner.root / 'output/result.xlsx'; path.write_bytes(b'not a workbook')
        if case == 'ambiguous':
            other = owner.root / 'output/other.xlsx'; other.write_bytes(b'also invalid')
            os.utime(path, ns=(1_000_000_000, 1_000_000_000))
            os.utime(other, ns=(1_000_000_000, 1_000_000_000))
        if case == 'policy':owner.events[0]['result']['error'] = {'code': 'workspace_policy_violation'}
        if case == 'unsafe':owner.events[0]['result']['execution']['event'] = {'safe_to_retry': False}
        if case == 'input_changed':source.write_text('changed')
    finally:owner.close()
    assert recover_submission(owner, 'call_limit')['status'] != 'accepted'
    assert owner.submission is None


def test_call_limit_default_recovers_and_opt_out_retains_failure(tmp_path):
    from tableflow.processing import ProcessingTask, ProcessingClaudeSDKEntry, OutputArtifactContract
    code = 'from pathlib import Path\nPath("output/result.csv").write_text("x\\n2\\n")'
    for enabled in (True, False):
        config = ProcessingClaudeSDKConfig(output_root=tmp_path / str(enabled) / 'private',
            swe_native_excel=False, swe_max_calls=1, swe_recover_submission=enabled,
            swe_offline_actions=[{'tool':'run_python','arguments':{'code':code}}])
        task = ProcessingTask('Edit.', [], tmp_path / str(enabled) / 'public',
            output_artifact_contract=OutputArtifactContract(kind='csv'))
        result = ProcessingClaudeSDKEntry(config).run_task(task)
        assert result.success is enabled
        assert result.task_outcome['explicit_submission'] is False
        assert result.task_outcome['stop_reason'] == 'call_limit'
        assert result.sdk_usage['credits'] == 0


def test_recovery_selection_prefers_declared_names_and_never_best_of_drafts(tmp_path):
    import os
    from tableflow.processing import ProcessingTask, OutputArtifactContract
    from tableflow.processing.runtime.swe_workspace import WorkspaceOwner
    from tableflow.processing.agents.swe_controller import recover_submission
    for named in (True, False):
        task=ProcessingTask('Edit.',[],tmp_path/'public',output_artifact_contract=OutputArtifactContract(
            kind='workbook',required_names=('answer.xlsx',) if named else ()))
        owner=WorkspaceOwner(task,tmp_path/str(named),native_enabled=False)
        from openpyxl import Workbook
        book=Workbook();book.save(owner.root/'output/answer.xlsx');book.close()
        invalid=owner.root/'output/newer.xlsx';invalid.write_bytes(b'broken final draft')
        os.utime(owner.root/'output/answer.xlsx',ns=(1_000_000_000,1_000_000_000))
        os.utime(invalid,ns=(2_000_000_000,2_000_000_000))
        owner.events=[{'tool':'run_python','result':{'execution':{'ok':True}}}]
        owner.close()
        result=recover_submission(owner,'call_limit',cleanup_confirmed=True)
        assert (result['status']=='accepted') is named


def test_recovery_work_fallback_and_read_only_cleanup_not_program_retry(tmp_path):
    from tableflow.processing import ProcessingTask, OutputArtifactContract
    from tableflow.processing.runtime.swe_workspace import WorkspaceOwner
    from tableflow.processing.agents.swe_controller import recover_submission
    task=ProcessingTask('Edit.',[],tmp_path/'public',output_artifact_contract=OutputArtifactContract(kind='csv'))
    owner=WorkspaceOwner(task,tmp_path/'private',native_enabled=False)
    (owner.root/'work/final.csv').write_text('x\n2\n')
    owner.events=[{'tool':'table_native','result':{'execution':{
        'ok':False,'event':{'safe_to_retry':False}}}}]
    owner.close()
    assert recover_submission(owner,'call_limit')['status']=='blocked'
    recovered=recover_submission(owner,'call_limit',cleanup_confirmed=True)
    assert recovered['status']=='accepted' and recovered['provider_calls']==0
    assert owner.submission['workspace_paths']==['work/final.csv']


def test_private_public_overlap_rejected_before_model_execution(tmp_path, monkeypatch):
    from tableflow.processing import ProcessingTask, ProcessingClaudeSDKEntry
    from tableflow.processing.agents import swe_controller
    calls = []
    monkeypatch.setattr(swe_controller, 'run_swe_task', lambda *args: calls.append(args))
    config = _offline_config(tmp_path)
    with pytest.raises(ValueError, match='Private run root'):
        ProcessingClaudeSDKEntry(config).run_task(ProcessingTask('Edit.', [], tmp_path))
    assert not calls


@pytest.mark.parametrize("encoding", ["gbk", "ascii", "utf-8"])
def test_console_encoding_does_not_change_raw_audit_record(encoding):
    buffer = io.BytesIO()
    stream = io.TextIOWrapper(buffer, encoding=encoding)
    handler = _RichHandlerWithEmoji("👋", console=Console(file=stream, force_terminal=False),
                                   show_time=False, show_path=False)
    record = logging.LogRecord("test", logging.INFO, __file__, 1,
                               "中文 👋", (), None)
    handler.emit(record)
    stream.flush()
    assert buffer.getvalue()
    assert record.getMessage() == "中文 👋"
    if encoding == "utf-8":
        assert "👋" in buffer.getvalue().decode(encoding)
