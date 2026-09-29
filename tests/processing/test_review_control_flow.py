"""No-provider checks for reviewer-discovered completion regressions."""
import asyncio


def test_expired_task_deadline_cannot_receive_fresh_provider_budget(monkeypatch):
    from tableflow.processing.runtime import standalone_runner as runner
    from unittest.mock import AsyncMock
    monkeypatch.setenv("DF_PROCESSING_SDK_PROVIDER_TASK_TIMEOUT_SEC", "600")
    monkeypatch.setattr(runner.time, "monotonic", lambda: 100.0)
    call = AsyncMock()
    monkeypatch.setattr(runner, "run_processing_orchestrator", call)
    with pytest.raises(runner.ProcessingRuntimePause) as raised:
        asyncio.run(runner._run_processing_orchestrator_with_task_timeout(
            task_deadline_monotonic=99.0,
        ))
    assert call.call_count == 0
    from tableflow.processing.runtime.execution_events import normalize_execution_event
    event = normalize_execution_event(raised.value.control_event)
    assert event["code"] == "task_total_timeout"


def test_task_deadline_not_inferred_from_script_timeout(monkeypatch):
    from tableflow.processing.runtime.config import SDKProcessingConfig
    monkeypatch.delenv("DF_PROCESSING_SDK_TASK_TOTAL_TIMEOUT_SEC", raising=False)
    monkeypatch.setenv("DF_PROCESSING_SDK_EXEC_TIMEOUT_SEC", "180")
    cfg = SDKProcessingConfig.from_state({"request": {"model": "offline-test"}})
    assert cfg.execution_timeout_sec == 180
    assert cfg.task_total_timeout_sec == 0
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tableflow.processing.agents import orchestrator as module
from tableflow.processing.runtime.models import SDKProcessingPayload


def test_bad_optional_formula_graph_does_not_discard_valid_delivery_fields():
    payload = {
        "final_script": "print(1)",
        "output_files": ["result.xlsx"],
        "task_formula_graph": {"requirements": [{"target_id": ""}]},
    }
    try:
        SDKProcessingPayload.model_validate(payload)
    except Exception as validation_error:
        recovered, warning = module._recover_payload_without_invalid_optional_metadata(
            payload,
            validation_error=validation_error,
        )
    else:  # pragma: no cover - protects the test if the model contract changes.
        pytest.fail("fixture must contain invalid optional formula metadata")
    assert recovered is not None
    assert recovered.final_script == "print(1)"
    assert recovered.output_files == ["result.xlsx"]
    assert warning is not None
    assert "output_files" not in warning["field"]


def test_bad_output_files_is_not_silently_recovered_as_omitted_metadata():
    payload = {"final_script": "print(1)", "output_files": 42}
    with pytest.raises(Exception) as raised:
        SDKProcessingPayload.model_validate(payload)
    recovered, warning = module._recover_payload_without_invalid_optional_metadata(
        payload,
        validation_error=raised.value,
    )
    assert recovered is None
    assert warning is None
    normalized = module._normalize_payload_for_schema(payload)
    assert normalized["output_files"] == 42


def test_static_cycle_reaches_same_session_repair(monkeypatch):
    payload = SDKProcessingPayload(selected_candidate_id="candidate_1")
    failure = {"candidate_id": "candidate_1", "stage": "publication",
               "type": "static_formula_cycle", "evidence_source": "static_formula_topology"}
    validation = {"selected_candidate_id": "candidate_1", "submission_failure": failure,
                  "factual_blockers": ["new_static_formula_cycle"], "execution_verified": False}
    artifacts = module.SDKProcessingArtifacts()
    session = Mock(remaining_executions=2)
    session.validation_for_candidate.return_value = validation

    def materialize(value, _session, result):
        value.candidate_probe_validation = validation
        result.completion_action = SimpleNamespace(kind="invalid")
        return value

    class ReachedRepair(Exception):
        pass

    async def query(*_args):
        raise ReachedRepair()

    monkeypatch.setattr(module, "_materialize_selected_candidate", materialize)
    monkeypatch.setattr(module, "_attach_candidate_probe_validation", lambda *_args: validation)
    prompt = Mock(return_value="candidate_1 cycle")
    monkeypatch.setattr(module, "_objective_candidate_repair_prompt", prompt)
    monkeypatch.setattr(module, "_query_and_drain_with_provider_retry", query)
    with pytest.raises(ReachedRepair):
        asyncio.run(module._confirm_probed_final_script(
            client=None, payload=payload, artifacts=artifacts, session=session,
            prompt_payload={}, graph_session=None,
        ))
    assert prompt.call_args.kwargs["candidate_id"] == "candidate_1"
