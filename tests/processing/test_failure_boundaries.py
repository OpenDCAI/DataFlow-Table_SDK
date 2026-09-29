"""Cross-entry regression checks. No provider calls or benchmark answers."""
import asyncio
from contextlib import contextmanager
import hashlib
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from tableflow.processing.agents import orchestrator as orch
from tableflow.processing.agents.orchestrator import _candidate_probe_root
from tableflow.processing.config import ProcessingClaudeSDKConfig
from tableflow.processing.entry import ProcessingTask
from tableflow.processing.runtime import standalone_runner as outer
from tableflow.processing.runtime import workbook_service as service
from tableflow.processing.runtime.candidate_probe import CandidateProbeSession
from tableflow.processing.runtime.config import SDKProcessingConfig
from tableflow.processing.runtime.execution_events import (
    make_execution_event,
    dispatch_execution_event,
    merge_execution_events,
)
from tableflow.processing.runtime.models import SDKProcessingPayload
from tableflow.processing.runtime.workbook_service import _service_error_details, WorkbookTransactionInvalid
from tableflow.processing.sandbox.python_runner import (
    PythonExecutionResult,
    run_solution_script,
    _run_command,
    _read_uncaught_event,
    _service_failure_from_output,
    _apply_service_owner_facts,
)
from tableflow.processing.sandbox import python_runner as runner
from tableflow.processing.sandbox import tableflow_workbook as workbook_client
from tableflow.processing.tools.processing_tools import _public_candidate_receipt


SCRIPT = """import argparse
from pathlib import Path
p = argparse.ArgumentParser()
p.add_argument('--input')
p.add_argument('--output_path_dir')
a = p.parse_args()
BODY
"""


def test_same_session_script_error_receipt_revision_and_explicit_selection(tmp_path):
    workspace = tmp_path / "input"
    workspace.mkdir()
    (workspace / "input.csv").write_text("value\n1\n", encoding="utf-8")
    session = CandidateProbeSession(workspace_root=workspace, probe_root=tmp_path / "probe",
                                    max_executions=2, excel_recalculation_mode="off")
    # The writer is present, but execution fails first with the original date
    # error. This exercises the real sandbox subprocess, not a fake exit code.
    failed = SCRIPT.replace("BODY", "from datetime import datetime\n"
        "datetime.strptime('42263.0', '%Y-%m-%d %H:%M:%S')\n"
        "Path(a.output_path_dir, 'output.csv').write_text('value\\n2\\n')")
    first = session.execute(failed)
    receipt = _public_candidate_receipt(first)
    assert first["dispatch_decision"] == "feedback_to_model"
    assert "ValueError" in receipt["execution"]["stderr_tail"]
    assert not session.pending_control_event
    assert session.remaining_executions == 1
    second = session.execute(SCRIPT.replace("BODY", "Path(a.output_path_dir, 'output.csv').write_text('value\\n2\\n')"))
    assert second["execution"]["ok"]
    assert session.model_selected_candidate_id == ""
    assert session.record_model_selection(second["candidate_id"])
    assert session.model_selected_candidate_id == second["candidate_id"]
    assert len(session.physical_executions) == 2


def test_candidate_probe_root_is_stable_for_one_workspace(tmp_path):
    workspace = tmp_path / 'task' / 'w'
    first = _candidate_probe_root(workspace)
    second = _candidate_probe_root(workspace.resolve())
    assert first == second
    assert _candidate_probe_root(tmp_path / 'other' / 'w') != first
    assert _candidate_probe_root(workspace, session_id='session-a') != first


def test_outer_physical_event_uses_shared_durable_gate_without_candidate_budget(tmp_path):
    workspace = tmp_path / 'input'
    workspace.mkdir()
    probe_root = tmp_path / 'probe'
    session = CandidateProbeSession(
        workspace_root=workspace,
        probe_root=probe_root,
        max_executions=0,
        excel_recalculation_mode='off',
    )
    event = make_execution_event(
        stage='python',
        code='excel_wait_timeout',
        state='interrupted',
        origin='external_infrastructure',
        model_actionable=False,
        effects={
            'request': 'partial',
            'session': 'private_open_workbook',
            'script': 'started_unknown',
        },
        recovery_action='wait_operator',
        safe_to_retry=None,
        cause_evidence={
            'retry_safety_owner': 'workbook_service',
            'request_id': 'req-1',
            'method': 'final_script',
        },
    )
    recorded = session.record_physical_execution_event(event)
    assert recorded['recorded'] is True
    assert recorded['dispatch_decision'] == 'pause_external'
    assert session.remaining_executions == 0
    assert session.execution_gate['status'] == 'blocked'
    assert session.execution_gate['execution_identity']['candidate_id'] == 'final_script'
    assert session.execution_gate['execution_identity']['physical_execution_index'] == 1

    reloaded = CandidateProbeSession(
        workspace_root=workspace,
        probe_root=probe_root,
        max_executions=0,
        excel_recalculation_mode='off',
    )
    assert reloaded.execution_gate['status'] == 'blocked'
    identity = reloaded.execution_gate['execution_identity']
    wrong = reloaded.confirm_execution_cleanup(
        {
            'owner': 'workbook_service',
            'complete': True,
            'safe_to_retry': True,
            'workbook_close': 'ok',
            'excel_quit': 'ok',
            'host_lock_release': 'ok',
            'com_uninitialize': 'ok',
            'service_process_stopped': 'ok',
            'mailbox_removed': 'ok',
        },
        execution_identity={**identity, 'physical_execution_index': 2},
    )
    assert wrong['released'] is False
    released = reloaded.confirm_execution_cleanup(
        {
            'owner': 'workbook_service',
            'complete': True,
            'safe_to_retry': True,
            'workbook_close': 'ok',
            'excel_quit': 'ok',
            'host_lock_release': 'ok',
            'com_uninitialize': 'ok',
            'service_process_stopped': 'ok',
            'mailbox_removed': 'ok',
        },
        execution_identity=identity,
    )
    assert released == {'released': True, 'reason': 'owner_cleanup_confirmed'}
    assert reloaded.execution_gate == {}


def test_candidate_allowance_defaults_to_five_at_public_and_runtime_config(monkeypatch):
    monkeypatch.delenv('DF_PROCESSING_SDK_CANDIDATE_PROBE_MAX', raising=False)
    public = ProcessingClaudeSDKConfig(
        model_name='offline', api_key='offline', base_url='http://offline.invalid'
    )
    runtime = SDKProcessingConfig(model_name='offline')
    assert public.candidate_probe_max_executions == 5
    assert runtime.candidate_probe_max_executions == 5


@pytest.mark.parametrize("origin", ["harness", "external_infrastructure", "unknown"])
def test_outer_final_script_stops_non_model_fault_without_another_model_query(tmp_path, monkeypatch, origin):
    source = tmp_path / "input.csv"
    source.write_text("value\n1\n", encoding="utf-8")
    task = ProcessingTask(task_objective="Copy input.csv to output.csv", input_paths=[source],
                                output_dir=tmp_path / "run", task_id="offline", default_output_name="output.csv")
    calls = []

    async def model(**_kwargs):
        calls.append(1)
        return SDKProcessingPayload(final_script=SCRIPT.replace("BODY", "Path(a.output_path_dir, 'output.csv').write_text('value\\n1\\n')")), orch.SDKProcessingArtifacts(num_turns=1)

    async def no_incremental(**_kwargs):
        return None

    event = make_execution_event(stage="publication", code="injected_runtime_fault", state="failed",
                                 origin=origin, model_actionable=False)
    monkeypatch.setattr(outer, "_run_processing_orchestrator_with_task_timeout", model)
    monkeypatch.setattr(outer, "run_incremental_pipeline", no_incremental)
    monkeypatch.setattr(outer, "run_solution_script", lambda **_kwargs: PythonExecutionResult(
        1, "", "injected runtime fault", [], [], execution_event=event))
    with pytest.raises(orch.ProcessingRuntimePause) as captured:
        asyncio.run(outer.run_processing_task(task=task, config=ProcessingClaudeSDKConfig(
            model_name="offline", api_key="offline", base_url="http://offline.invalid",
            repair_rounds=2, candidate_probe_enabled=False, incremental_execution="off",
        )))
    assert calls == [1]
    assert captured.value.control_event["execution_event"]["origin"] == origin
    assert Path(captured.value.control_event["execution_result_path"]).is_file()


@pytest.mark.parametrize("origin,actionable", [("model_program", True), ("harness", False), ("unknown", None)])
def test_poisoned_transaction_preserves_first_cause(origin, actionable):
    cause = {"code": "first_failure", "origin": origin, "model_actionable": actionable,
             "phase": "mutation", "side_effects": "partial", "message": "first cause"}
    details, poison = _service_error_details(WorkbookTransactionInvalid(cause),
                                            method="close", request_id="last")
    assert poison
    assert details["code"] == "first_failure"
    assert details["origin"] == origin
    assert details["model_actionable"] is actionable
    assert details["details"]["blocked_operation"] == "close"


def test_unexpected_validation_bug_is_not_model_error():
    details, _ = _service_error_details(ValueError("internal conversion bug"),
        method="open", request_id="r", lifecycle_started=False)
    assert details["origin"] == "harness"
    assert details["model_actionable"] is False


@pytest.mark.parametrize("script", [
    SCRIPT.replace("BODY", "x = ("),
    SCRIPT.replace("BODY", "raise TypeError('wrong scalar shape')"),
    SCRIPT.replace("BODY", "raise KeyError('missing sheet')"),
])
def test_final_script_python_errors_remain_actionable(tmp_path, script):
    path = tmp_path / "script.py"
    path.write_text(script, encoding="utf-8")
    inputs = tmp_path / "input"
    inputs.mkdir()
    result = run_solution_script(script_path=path, input_dir=inputs,
                                 output_dir=tmp_path / "out", timeout_sec=10)
    assert not result.ok
    assert result.stderr
    assert dispatch_execution_event(result.execution_event) == "feedback_to_model"


def test_publication_io_failure_preserves_candidate_and_never_invokes_script(tmp_path, monkeypatch):
    source_root = tmp_path / "candidate"
    source_root.mkdir()
    source = source_root / "output.csv"
    source.write_text("value\n1\n", encoding="utf-8")
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    submission = {"valid": True, "candidate_id": "candidate_1", "output_dir": str(source_root),
                  "artifact_refs": [{"name": source.name, "path": str(source), "sha256": digest}]}
    attempt = tmp_path / "attempt"
    attempt.mkdir()
    def deny_copy(*_args, **_kwargs):
        raise PermissionError("destination temporarily locked")
    monkeypatch.setattr(outer.shutil, "copy2", deny_copy)
    result = outer._publish_selected_candidate(submission, attempt_dir=attempt,
                                               output_dir=attempt / "output")
    assert not result.ok
    assert result.execution_event["recovery_action"] == "resume_publication"
    assert dispatch_execution_event(result.execution_event) == "recover_locally"
    assert hashlib.sha256(source.read_bytes()).hexdigest() == digest


@pytest.mark.parametrize("response", ["API Error: 503 unavailable", "API Error: 429 rate limited"])
def test_real_synthetic_provider_errors_remain_recognized(response):
    assert orch._is_transient_provider_text(response)
    assert orch._is_transient_provider_exception(RuntimeError(response))


def test_code_exception_with_provider_words_remains_code_exception():
    assert not orch._is_transient_provider_exception(ValueError("timeout converting 503"))
    assert orch._is_transient_provider_exception(RuntimeError("connection reset by peer"))


@pytest.mark.parametrize("field,value", [
    ("state", []), ("origin", {}), ("model_actionable", "true"),
    ("effects", {"script": "not_started"}), ("recovery_action", ["retry_admission"]),
])
def test_malformed_event_never_raises_or_allows_execution(field, value):
    event = make_execution_event(stage='python', code='bad_fixture', state='failed')
    event[field] = value
    assert dispatch_execution_event(event) == 'fail_harness'


def test_zero_exit_with_proven_nonzero_cause_is_not_completed():
    event = make_execution_event(stage='python', code='process_exit', state='completed',
                                 cause_evidence={'returncode': 1})
    assert dispatch_execution_event(event) == 'fail_harness'


def test_program_cause_survives_late_service_close_failure():
    program = make_execution_event(
        stage="python", code="process_exit", state="failed",
        origin="model_program", model_actionable=True,
        termination_kind="error", safe_to_retry=True,
    )
    service = make_execution_event(
        stage="lifecycle", code="com_close_failed", state="failed",
        origin="unknown", model_actionable=None,
        termination_kind="interruption", recovery_action="wait_operator",
    )

    merged = merge_execution_events(program, service)

    assert merged["code"] == "process_exit"
    assert merged["origin"] == "model_program"
    assert merged["model_actionable"] is True
    assert merged["related_events"][0]["code"] == "com_close_failed"
    assert dispatch_execution_event(merged) == "feedback_to_model"


def test_explicit_service_causality_keeps_program_as_related_fact():
    program = make_execution_event(
        stage="python", code="process_exit", state="failed",
        origin="model_program", model_actionable=True,
    )
    service = make_execution_event(
        stage="workbook_operation", code="rpc_disconnected", state="failed",
        origin="external_infrastructure", model_actionable=False,
        recovery_action="retry_same_request",
        cause_evidence={"caused_program_exit": True},
    )

    merged = merge_execution_events(program, service)

    assert merged["code"] == "rpc_disconnected"
    assert merged["origin"] == "external_infrastructure"
    assert merged["related_events"][0]["code"] == "process_exit"
    assert dispatch_execution_event(merged) == "pause_external"


def test_process_streams_are_durable_and_bounded(tmp_path):
    capture_dir = tmp_path / "exec"
    completed = _run_command(
        [sys.executable, "-c", "import sys; print('out'); print('err', file=sys.stderr); sys.exit(1)"],
        cwd=tmp_path,
        env=dict(os.environ),
        timeout_sec=5,
        execution_dir=capture_dir,
    )

    assert completed.returncode == 1
    assert completed.stdout.strip() == "out"
    assert completed.stderr.strip() == "err"
    assert (capture_dir / "stdout.log").read_text(encoding="utf-8").strip() == "out"
    assert (capture_dir / "stderr.log").read_text(encoding="utf-8").strip() == "err"
    process_result = json.loads((capture_dir / "process_result.json").read_text(encoding="utf-8"))
    assert process_result["returncode"] == 1
    assert process_result["capture_complete"] is True
    assert completed.execution_evidence["process_result_file"].endswith("process_result.json")


def test_nonzero_exit_without_traceback_is_not_model_attributed(tmp_path):
    completed = _run_command(
        [sys.executable, "-c", "import sys; sys.exit(1)"],
        cwd=tmp_path,
        env=dict(os.environ),
        timeout_sec=5,
        execution_dir=tmp_path / "exec",
    )

    event = completed.execution_event
    assert event["origin"] == "unknown"
    assert event["model_actionable"] is None
    assert event["safe_to_retry"] is None
    assert dispatch_execution_event(event) == "pause_diagnosis"


def test_service_marker_proves_request_caused_uncaught_exit():
    service = make_execution_event(
        stage="workbook_operation", code="invalid_number_format", state="failed",
        origin="model_program", model_actionable=True,
        active_request_id="req-1", active_method="format",
        cause_evidence={"request_id": "req-1", "method": "format"},
    )
    matched = _service_failure_from_output(
        "WorkbookProtocolError: invalid [tableflow_service_failure request_id=req-1 method=format code=invalid_number_format]",
        [service],
        uncaught_event={
            "schema_version": "tableflow.processing.uncaught-event.v1",
            "exception_type": "WorkbookProtocolError",
            "traceback": (
                "Traceback (most recent call last):\\n"
                "WorkbookProtocolError: invalid [tableflow_service_failure "
                "request_id=req-1 method=format code=invalid_number_format]"
            ),
        },
    )

    assert matched is not None
    assert matched["cause_evidence"]["caused_program_exit"] is True
    assert matched["cause_evidence"]["client_observed_failure_marker"] is True


def test_client_adds_request_marker_to_service_error(monkeypatch, tmp_path):
    mailbox = tmp_path / "mailbox"
    mailbox.mkdir()
    monkeypatch.setenv("DF_WORKBOOK_MAILBOX", str(mailbox))
    monkeypatch.setattr(
        workbook_client.uuid,
        "uuid4",
        lambda: SimpleNamespace(hex="req-1"),
    )
    (mailbox / "req-1.response").write_text(
        json.dumps({
            "ok": False,
            "request_id": "req-1",
            "method": "format",
            "error": "WorkbookProtocolError: invalid format",
            "error_details": {
                "code": "invalid_number_format",
                "phase": "validation",
                "side_effects": "none",
            },
        }),
        encoding="utf-8",
    )

    with pytest.raises(workbook_client.WorkbookOperationError) as captured:
        workbook_client._call("format", sheet="Sheet1", address="A1")

    assert "tableflow_service_failure" in str(captured.value)
    assert captured.value.details["service_failure_marker"]["request_id"] == "req-1"


def _service_marker_event():
    return make_execution_event(
        stage="workbook_operation", code="invalid_number_format", state="failed",
        origin="model_program", model_actionable=True,
        active_request_id="req-1", active_method="format",
        cause_evidence={"request_id": "req-1", "method": "format"},
    )


def _run_with_uncaught_boundary(tmp_path, source, name):
    event_path = tmp_path / f"{name}-uncaught.json"
    execution_dir = tmp_path / f"{name}-exec"
    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(runner.__file__).resolve().parent)
    env["DF_PROCESSING_UNCAUGHT_EVENT_PATH"] = str(event_path)
    completed = _run_command(
        [sys.executable, "-c", source],
        cwd=tmp_path,
        env=env,
        timeout_sec=5,
        execution_dir=execution_dir,
    )
    return completed, _read_uncaught_event(event_path)


def test_caught_service_marker_then_unrelated_uncaught_error_is_not_causal(tmp_path):
    completed, uncaught = _run_with_uncaught_boundary(
        tmp_path,
        "import sys\n"
        "print('[tableflow_service_failure request_id=req-1 method=format code=invalid_number_format]', file=sys.stderr)\n"
        "raise ValueError('unrelated')\n",
        "caught-then-fail",
    )

    assert completed.returncode != 0
    assert uncaught is not None
    assert "ValueError: unrelated" in uncaught["traceback"]
    assert _service_failure_from_output(
        completed.stderr,
        [_service_marker_event()],
        uncaught_event=uncaught,
    ) is None


def test_service_marker_in_uncaught_exception_chain_is_causal(tmp_path):
    completed, uncaught = _run_with_uncaught_boundary(
        tmp_path,
        "raise RuntimeError('[tableflow_service_failure request_id=req-1 method=format code=invalid_number_format]')\n",
        "uncaught-service",
    )

    assert completed.returncode != 0
    assert uncaught is not None
    matched = _service_failure_from_output(
        completed.stderr,
        [_service_marker_event()],
        uncaught_event=uncaught,
    )
    assert matched is not None
    assert matched["cause_evidence"]["caused_program_exit"] is True


def test_caught_service_marker_then_success_has_no_uncaught_causality(tmp_path):
    completed, uncaught = _run_with_uncaught_boundary(
        tmp_path,
        "import sys\n"
        "print('[tableflow_service_failure request_id=req-1 method=format code=invalid_number_format]', file=sys.stderr)\n"
        "sys.exit(0)\n",
        "caught-then-success",
    )

    assert completed.returncode == 0
    assert uncaught is None
    assert _service_failure_from_output(
        completed.stderr,
        [_service_marker_event()],
        uncaught_event=uncaught,
    ) is None


def test_run_solution_script_carries_uncaught_boundary_to_result(tmp_path):
    inputs = tmp_path / "input"
    inputs.mkdir()
    script = tmp_path / "candidate.py"
    script.write_text(
        SCRIPT.replace("BODY", "raise ValueError('generated failure')"),
        encoding="utf-8",
    )

    result = run_solution_script(
        script_path=script,
        input_dir=inputs,
        output_dir=tmp_path / "output",
        timeout_sec=5,
        sandbox_enabled=True,
    )

    assert result.execution_event["origin"] == "model_program"
    assert result.execution_event["model_actionable"] is True
    assert result.execution_evidence["uncaught_event"]["exception_type"] == "ValueError"


def test_service_failure_does_not_infer_retry_safety():
    program = make_execution_event(
        stage="python", code="process_exit", state="failed",
        origin="model_program", model_actionable=True,
        effects={"request": "unknown", "session": "unknown", "script": "started_unknown"},
    )
    service = make_execution_event(
        stage="lifecycle", code="com_close_failed", state="failed",
        origin="unknown", model_actionable=None,
        effects={"request": "unknown", "session": "unknown", "script": "started_unknown"},
    )

    merged = merge_execution_events(program, service)
    assert merged["safe_to_retry"] is None


def test_service_owner_cleanup_is_the_only_retry_authority():
    event = make_execution_event(
        stage="python", code="process_exit", state="failed",
        origin="model_program", model_actionable=True,
    )
    unresolved = _apply_service_owner_facts(
        event,
        {"owner_cleanup": {"complete": None}},
    )
    assert unresolved["safe_to_retry"] is None
    denied = _apply_service_owner_facts(
        event,
        {"owner_cleanup": {"complete": False}},
    )
    assert denied["safe_to_retry"] is False
    confirmed = _apply_service_owner_facts(
        event,
        {"owner_cleanup": {"complete": True}},
    )
    assert confirmed["safe_to_retry"] is True


def test_recovery_requires_owner_cleanup_confirmation():
    event = make_execution_event(
        stage="admission_wait", code="worker_unavailable", state="interrupted",
        origin="external_infrastructure", model_actionable=False,
        effects={"request": "none", "session": "none", "script": "not_started"},
        recovery_action="retry_admission",
    )
    assert dispatch_execution_event(event) == "pause_external"
    event["safe_to_retry"] = True
    assert dispatch_execution_event(event) == "recover_locally"


def test_model_feedback_does_not_start_second_execution_until_cleanup_confirmed(
    tmp_path, monkeypatch,
):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "input.csv").write_text("value\n1\n", encoding="utf-8")
    calls = []

    def run_blocked(**kwargs):
        calls.append(kwargs)
        output = Path(kwargs["output_dir"])
        output.mkdir(parents=True, exist_ok=True)
        artifact = output / "output.csv"
        artifact.write_text("value\n2\n", encoding="utf-8")
        return PythonExecutionResult(
            returncode=1,
            stdout="",
            stderr="ValueError: candidate failure",
            command=[],
            output_files=[str(artifact)],
            execution_event=make_execution_event(
                stage="python", code="process_exit", state="failed",
                origin="model_program", model_actionable=True,
                cause_evidence={"retry_safety_owner": "test_owner"},
                effects={
                    "request": "partial", "session": "unknown",
                    "script": "started_unknown",
                },
                recovery_action="none", safe_to_retry=False,
            ),
        )

    monkeypatch.setattr(
        "tableflow.processing.runtime.candidate_probe.run_solution_script",
        run_blocked,
    )
    session = CandidateProbeSession(
        workspace_root=workspace,
        probe_root=tmp_path / "probe",
        max_executions=3,
        excel_recalculation_mode="off",
    )
    script = (
        "import argparse\n"
        "from pathlib import Path\n"
        "parser = argparse.ArgumentParser()\n"
        "parser.add_argument('--input')\n"
        "parser.add_argument('--output_path_dir')\n"
        "args = parser.parse_args()\n"
        "Path(args.output_path_dir).mkdir(parents=True, exist_ok=True)\n"
        "Path(args.output_path_dir, 'output.csv').write_text('value\\n2\\n')\n"
    )

    first = session.execute(script)
    assert first["dispatch_decision"] == "feedback_to_model"
    assert first["execution"]["execution_event"]["model_actionable"] is True
    assert first["execution"]["execution_event"]["safe_to_retry"] is False
    assert len(calls) == 1

    blocked = session.execute(script)
    assert blocked["accepted"] is False
    assert blocked["reason"] == "execution_blocked_until_cleanup_confirmed"
    assert blocked["physical_execution_started"] is False
    assert blocked["execution_event"]["code"] == "process_exit"
    assert len(calls) == 1

    # The gate is durable: a process restart cannot turn an unconfirmed
    # partial execution into an implicit retry permission.
    reloaded = CandidateProbeSession(
        workspace_root=workspace,
        probe_root=tmp_path / "probe",
        max_executions=3,
        excel_recalculation_mode="off",
    )
    reloaded_blocked = reloaded.execute(script + "# restarted candidate\\n")
    assert reloaded_blocked["reason"] == "execution_blocked_until_cleanup_confirmed"
    assert reloaded_blocked["physical_execution_started"] is False
    assert reloaded_blocked["execution_event"]["code"] == "process_exit"
    assert len(calls) == 1

    gate_identity = dict(reloaded.execution_gate["execution_identity"])
    released = reloaded.confirm_execution_cleanup(
        {
            "owner": "test_owner",
            "child": {
                "complete": True,
                "safe_to_retry": True,
                "workbook_close": "not_needed",
                "excel_quit": "not_needed",
                "host_lock_release": "not_needed",
                "com_uninitialize": "ok",
                "errors": [],
            },
            "parent": {
                "service_process_stopped": True,
                "mailbox_removed": True,
                "errors": [],
            },
            "complete": True,
            "safe_to_retry": True,
            "errors": [],
        },
        execution_identity=gate_identity,
    )
    assert released["released"] is True
    resumed = reloaded.execute(script + "# revised candidate\\n")
    assert resumed["dispatch_decision"] == "feedback_to_model"
    assert len(calls) == 2


def test_native_runner_preserves_program_error_after_service_close_error(tmp_path, monkeypatch):
    script = tmp_path / "candidate.py"
    script.write_text(
        "from tableflow_workbook import open_workbook\n"
        "open_workbook('input.xlsx', 'output.xlsx')\n",
        encoding="utf-8",
    )
    output = tmp_path / "out"
    output.mkdir()
    records = {
        "__service_execution__": make_execution_event(
            stage="lifecycle", code="com_close_failed", state="failed",
            origin="unknown", model_actionable=None,
            recovery_action="wait_operator",
        )
    }

    @contextmanager
    def fake_service(*_args, **_kwargs):
        yield {}, records

    def execute(**_kwargs):
        return PythonExecutionResult(
            1, "", "ValueError: bad date conversion", [], [],
            execution_event=make_execution_event(
                stage="python", code="process_exit", state="failed",
                origin="model_program", model_actionable=True,
                safe_to_retry=True,
            ),
        )

    monkeypatch.setattr(service, "workbook_service", fake_service)
    monkeypatch.setattr(runner, "_run_prepared_solution_inner", execute)

    result = runner._run_prepared_solution_script(
        script_path=script, input_dir=tmp_path, output_dir=output, timeout_sec=3,
    )

    assert result.execution_event["code"] == "process_exit"
    assert result.execution_event["origin"] == "model_program"
    assert result.execution_event["related_events"][0]["code"] == "com_close_failed"
    assert dispatch_execution_event(result.execution_event) == "feedback_to_model"


def test_timeout_persists_partial_stream_before_kill(tmp_path):
    capture_dir = tmp_path / "exec"
    completed = _run_command(
        [sys.executable, "-c", "import sys,time; print('before', flush=True); print('warn', file=sys.stderr, flush=True); time.sleep(30)"],
        cwd=tmp_path,
        env=dict(os.environ),
        timeout_sec=1,
        total_timeout_sec=3,
        execution_dir=capture_dir,
    )

    assert completed.returncode == 124
    assert "before" in completed.stdout
    assert "warn" in completed.stderr
    assert "limit" in completed.stderr
    assert (capture_dir / "stdout.log").exists()
    assert (capture_dir / "stderr.log").exists()
    process_result = json.loads((capture_dir / "process_result.json").read_text(encoding="utf-8"))
    assert process_result["returncode"] == 124
    assert process_result["timeout_code"] == "python_activity_timeout"


def test_public_receipt_exposes_capture_facts_but_not_private_paths():
    event = make_execution_event(
        stage="python", code="process_exit", state="failed",
        origin="model_program", model_actionable=True,
    )
    event["output_capture"] = {
        "capture_complete": True,
        "truncated": True,
        "stdout_bytes": 12,
        "stderr_bytes": 34,
        "stdout_file": r"C:\private\stdout.log",
        "stderr_file": r"C:\private\stderr.log",
    }
    receipt = _public_candidate_receipt({
        "accepted": True,
        "candidate_id": "candidate_1",
        "execution": {
            "ok": False, "returncode": 1,
            "stdout_tail": "out", "stderr_tail": "err",
            "execution_event": event,
        },
        "artifacts": [],
    })

    capture = receipt["execution"]["output_capture"]
    assert capture == {
        "capture_complete": True, "truncated": True,
        "stdout_bytes": 12, "stderr_bytes": 34,
    }
    assert "stdout_file" not in str(receipt)
    assert "stderr_file" not in str(receipt)
