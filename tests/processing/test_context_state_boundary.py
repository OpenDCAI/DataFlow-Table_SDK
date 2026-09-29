import asyncio
from types import SimpleNamespace
import pytest
from claude_agent_sdk.types import AssistantMessage, TextBlock
from tableflow.processing.agents import orchestrator as o


def test_task_state_stable_isolated_and_explicit_failure(tmp_path, monkeypatch):
    monkeypatch.delenv('CLAUDE_CONFIG_DIR', raising=False)
    a = o._prepare_sdk_state_env(tmp_path/'a'/'w', {})
    assert a == o._prepare_sdk_state_env(tmp_path/'a'/'w', {})
    assert a != o._prepare_sdk_state_env(tmp_path/'b'/'w', {})
    blocker = tmp_path/'file'
    blocker.write_text('not a directory')
    with pytest.raises(o.ProcessingRuntimePause) as caught:
        o._prepare_sdk_state_env(tmp_path/'w', {'CLAUDE_CONFIG_DIR':str(blocker)})
    assert caught.value.control_event['execution_event']['model_actionable'] is False


def test_compaction_error_pauses_before_answer_parser():
    class Client:
        async def receive_response(self):
            yield AssistantMessage(content=[TextBlock(text="Prompt is too long · automatic compaction failed: EPERM: operation not permitted, mkdir 'state/projects'")], model='test')
    with pytest.raises(o.ProcessingRuntimePause) as caught:
        asyncio.run(o._drain(Client(), o.SDKProcessingArtifacts()))
    assert caught.value.control_event['execution_event']['code'] == 'context_state_write_failed'
    assert caught.value.control_event['execution_event']['safe_to_retry'] is False


def test_script_error_and_quoted_diagnostic_not_context_failure():
    assert o._context_failure_code("ValueError: bad value") is None
    assert o._context_failure_code('print("Prompt is too long · automatic compaction failed: EPERM mkdir")') is None
    assert o._context_failure_code('Prompt is too long · automatic compaction failed: no space left') == 'context_compaction_failed'
