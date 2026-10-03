"""Focused offline checks for WBC infrastructure recovery boundaries."""

from __future__ import annotations

import asyncio
import os
import sys
import time
from types import SimpleNamespace
from pathlib import Path

import pytest

from openpyxl import Workbook

from tableflow.processing.runtime.candidate_probe import CandidateProbeSession
from tableflow.processing.agents.orchestrator import (
    ProcessingRuntimeSubmission,
    ProcessingRuntimePause,
    SDKProcessingArtifacts,
    _drain,
    _response_idle_timeout_seconds,
)
from tableflow.processing.runtime.execution_events import dispatch_execution_event
from tableflow.processing.runtime import standalone_runner
from tableflow.processing.runtime.workbook_service import (
    WorkbookServiceStartupError,
    _read_service_state,
    _write_service_state,
    workbook_service,
)
from tableflow.processing.sandbox.python_runner import PythonExecutionResult, _run_command


@pytest.mark.skipif(os.name != "nt", reason="Windows Excel startup flags")
def test_private_excel_fallback_starts_hidden_without_hiding_user_excel(
    tmp_path: Path, monkeypatch,
) -> None:
    from tableflow.processing.runtime import excel_recalculation as runtime

    executable = (tmp_path / "EXCEL.EXE").resolve()
    user_excel = SimpleNamespace(Path=str(tmp_path), pid=90, Visible=True)
    private_excel = SimpleNamespace(Path=str(tmp_path), pid=202, Visible=True)
    starts = []

    def start(command, **kwargs):
        starts.append((command, kwargs))
        return SimpleNamespace(pid=202, poll=lambda: None)

    monkeypatch.setattr(runtime, "_excel_process_ids", lambda: {90})
    monkeypatch.setattr(runtime, "_excel_process_id", lambda app: app.pid)
    monkeypatch.setattr(runtime, "_capture_owned_pid", lambda pid: runtime._OwnedPID(pid, 100, str(executable)))
    monkeypatch.setattr(runtime, "_application_has_bootstrap", lambda app, path: True)
    monkeypatch.setattr(runtime.subprocess, "Popen", start)
    monkeypatch.setattr(runtime, "_find_excel_application_by_window",
                        lambda *args, **kwargs: private_excel)
    app, method = runtime._open_excel_application(
        SimpleNamespace(DispatchEx=lambda _, **kw: user_excel), executable,
        owned_pid_file=tmp_path / "owned.json",
    )

    assert app is private_excel
    assert method == "verified_explicit_excel_rot_binding"
    assert len(starts) == 1
    startup = starts[0][1].get("startupinfo")
    assert startup is not None
    assert startup.dwFlags & runtime.subprocess.STARTF_USESHOWWINDOW
    assert startup.wShowWindow == runtime.subprocess.SW_HIDE
    assert private_excel.Visible is False
    assert user_excel.Visible is True


def test_verified_private_com_excel_is_hidden_before_return(tmp_path, monkeypatch):
    from tableflow.processing.runtime import excel_recalculation as runtime

    app = SimpleNamespace(Path=str(tmp_path), pid=202, Visible=True)
    # Host-state isolation. The startup route and the registered COM server are
    # machine state: a real WPS registration (`et.exe`) or an explicit route
    # makes the verified DispatchEx path unreachable, and the code then falls
    # through to the explicit-binary route, which launches whatever binary it
    # was configured with -- here a test path. Neither condition may decide
    # whether this test exercises the route it names.
    monkeypatch.delenv("DF_PROCESSING_EXCEL_STARTUP_ROUTE", raising=False)
    monkeypatch.setattr(runtime, "_registered_excel_server", lambda: "EXCEL.EXE")
    monkeypatch.setattr(runtime, "_excel_process_ids", lambda: {90})
    monkeypatch.setattr(runtime, "_excel_process_id", lambda app: app.pid)
    monkeypatch.setattr(runtime, "_capture_owned_pid", lambda pid: runtime._OwnedPID(pid, 100, str(tmp_path / 'EXCEL.EXE')))
    # The window guard starts a thread that polls real process handles; it is a
    # production side effect, not part of what this assertion is about.
    monkeypatch.setattr(runtime, "_start_owned_window_guard", lambda owned_pid: None)
    spawned: list[tuple] = []
    monkeypatch.setattr(runtime.subprocess, "Popen",
                        lambda *args, **kwargs: spawned.append((args, kwargs)))

    returned, method = runtime._open_excel_application(
        SimpleNamespace(DispatchEx=lambda _, **kw: app), (tmp_path / "EXCEL.EXE").resolve(),
    )
    assert returned is app
    assert method == "verified_private_com_dispatch"
    assert app.Visible is False
    # The verified DispatchEx route binds an existing COM object; it must never
    # start a process. Asserting this keeps a host-state fallthrough from being
    # mistaken for a pass.
    assert spawned == [], f"verified DispatchEx route started a subprocess: {spawned}"


def test_python_timeout_terminates_only_the_solution_process_tree(tmp_path: Path) -> None:
    completed = _run_command(
        [sys.executable, "-c", "import time; print('started', flush=True); time.sleep(30)"],
        cwd=tmp_path,
        env=dict(os.environ),
        timeout_sec=1,
    )

    assert completed.returncode == 124
    assert "started" in completed.stdout
    event = completed.execution_event
    assert event["schema_version"] == "tableflow.processing.execution-event.v2"
    assert event["code"] == "python_activity_timeout"
    assert event["state"] == "interrupted"
    # The low-level runner can prove this was a pure Python activity timeout
    # because no Workbook request was in flight; it still leaves retry safety
    # to the owner.
    assert event["origin"] == "model_program"
    assert event["model_actionable"] is True
    assert event["safe_to_retry"] is None
    assert event["model_actionable"] is True
    assert event["termination_kind"] == "resource_limit"
    assert event["recovery_action"] == "wait_operator"
    assert event["effects"]["script"] == "unknown"
    assert event["cause_evidence"]["timing_complete"] is True
    assert dispatch_execution_event(event) == "feedback_to_model"


def test_generated_script_exception_is_returned_for_model_revision(tmp_path: Path) -> None:
    completed = _run_command(
        [sys.executable, "-c", "raise ValueError('bad generated conversion')"],
        cwd=tmp_path,
        env=dict(os.environ),
        timeout_sec=5,
    )

    event = completed.execution_event
    assert completed.returncode != 0
    assert event["code"] == "process_exit"
    # _run_command deliberately exposes only process facts.  The high-level
    # run_solution_script path classifies a traceback as model-actionable.
    assert event["origin"] == "unknown"
    assert event["model_actionable"] is None
    assert event["cause_evidence"]["entrypoint"] == "generated_solution_program"
    assert dispatch_execution_event(event) == "pause_diagnosis"


def test_controlled_workbook_wait_does_not_consume_activity_budget(tmp_path: Path) -> None:
    state_path = tmp_path / "service-state.json"
    state_path.write_text(
        '{"state":"running","stage":"workbook_operation",'
        '"active_request_id":"request-1","active_method":"read"}',
        encoding="utf-8",
    )

    completed = _run_command(
        [sys.executable, "-c", "import time; time.sleep(1.4); print('done')"],
        cwd=tmp_path,
        env=dict(os.environ),
        timeout_sec=1,
        controlled_wait_state_path=state_path,
    )

    assert completed.returncode == 0
    assert completed.stdout.strip() == "done"


def test_missing_workbook_timing_uses_total_unknown_timeout(
    tmp_path: Path, monkeypatch,
) -> None:
    monkeypatch.setenv("DF_PROCESSING_SDK_TOTAL_EXEC_TIMEOUT_SEC", "1")
    completed = _run_command(
        [sys.executable, "-c", "import time; time.sleep(10)"],
        cwd=tmp_path,
        env=dict(os.environ),
        timeout_sec=1,
        controlled_wait_state_path=tmp_path / "missing-state.json",
    )

    event = completed.execution_event
    assert event["code"] == "python_total_timeout"
    assert event["origin"] == "unknown"
    assert event["model_actionable"] is None
    assert event["cause_evidence"]["timing_complete"] is False
    assert dispatch_execution_event(event) == "pause_diagnosis"


def test_runtime_pause_stops_before_next_provider_message() -> None:
    class FakeClient:
        yielded = 0

        async def receive_response(self):
            self.yielded += 1
            yield object()
            self.yielded += 1
            yield object()

    client = FakeClient()
    artifacts = SDKProcessingArtifacts()
    artifacts._candidate_probe_session = SimpleNamespace(  # type: ignore[attr-defined]
        pending_control_event={
            "decision": "pause_diagnosis",
            "execution_event": {"code": "python_total_timeout"},
        }
    )

    with pytest.raises(ProcessingRuntimePause):
        asyncio.run(_drain(client, artifacts))
    assert client.yielded == 1
    assert artifacts.runtime_control_event["decision"] == "pause_diagnosis"


def test_validated_submission_stops_provider_before_next_message() -> None:
    class FakeClient:
        yielded = 0

        async def receive_response(self):
            self.yielded += 1
            yield object()
            self.yielded += 1
            yield object()

    client = FakeClient()
    artifacts = SDKProcessingArtifacts()
    artifacts._candidate_probe_session = SimpleNamespace(  # type: ignore[attr-defined]
        pending_submission=lambda: {
            "status": "ready",
            "candidate_id": "candidate_1",
        },
        pending_control_event={},
    )

    with pytest.raises(ProcessingRuntimeSubmission) as raised:
        asyncio.run(_drain(client, artifacts))
    assert client.yielded == 1
    assert raised.value.submission_event["candidate_id"] == "candidate_1"
    assert artifacts.runtime_submission_event["status"] == "ready"


def test_response_idle_timeout_is_independent_of_local_execution(monkeypatch) -> None:
    monkeypatch.setenv("DF_PROCESSING_SDK_PROVIDER_TIMEOUT_SEC", "300")
    monkeypatch.setenv("DF_PROCESSING_SDK_CANDIDATE_PROBE_TIMEOUT_SEC", "180")
    monkeypatch.delenv("DF_PROCESSING_SDK_TOTAL_EXEC_TIMEOUT_SEC", raising=False)

    assert _response_idle_timeout_seconds() == 300.0


def test_task_wall_clock_limit_is_a_structured_pause(monkeypatch) -> None:
    async def never_finishes(**_kwargs):
        await asyncio.sleep(10)

    monkeypatch.setenv("DF_PROCESSING_SDK_PROVIDER_TASK_TIMEOUT_SEC", "0.01")
    monkeypatch.setattr(
        standalone_runner, "run_processing_orchestrator", never_finishes
    )

    with pytest.raises(ProcessingRuntimePause) as captured:
        asyncio.run(
            standalone_runner._run_processing_orchestrator_with_task_timeout()
        )
    event = captured.value.control_event
    assert event["code"] == "task_total_timeout"
    assert event["termination_kind"] == "resource_limit"
    assert event["decision"] == "pause_diagnosis"


def test_idle_workbook_service_has_no_global_lifetime_deadline(tmp_path: Path) -> None:
    inputs = tmp_path / "inputs"
    outputs = tmp_path / "outputs"
    inputs.mkdir(); outputs.mkdir()

    with workbook_service(inputs, outputs, 5) as (service_env, _records):
        state_path = Path(service_env["DF_WORKBOOK_STATE_PATH"])
        # The removed lifetime watchdog fired at timeout + 5 seconds even
        # while the service was healthy and idle.
        time.sleep(10.5)
        state = _read_service_state(state_path)
        assert state["stage"] == "service_ready"
        assert state["state"] == "running"


def test_candidate_probe_preserves_existing_physical_evidence(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    workbook = Workbook()
    workbook.active["A1"] = "input"
    workbook.save(workspace / "input.xlsx")

    probe_root = tmp_path / "probe"
    existing = probe_root / "p1"
    existing.mkdir(parents=True)
    (existing / "sentinel.txt").write_text("keep", encoding="utf-8")

    script = """
import argparse
import shutil
from pathlib import Path

parser = argparse.ArgumentParser()
parser.add_argument('--input', required=True)
parser.add_argument('--output_path_dir', required=True)
args = parser.parse_args()
output = Path(args.output_path_dir)
output.mkdir(parents=True, exist_ok=True)
shutil.copy(Path(args.input) / 'input.xlsx', output / 'output.xlsx')
"""
    session = CandidateProbeSession(
        workspace_root=workspace,
        probe_root=probe_root,
        max_executions=1,
        excel_recalculation_mode="off",
    )
    observation = session.execute(script)

    assert observation["accepted"] is True
    assert observation["candidate_id"] == "candidate_1"
    assert (existing / "sentinel.txt").read_text(encoding="utf-8") == "keep"
    physical_dirs = sorted(item.name for item in probe_root.iterdir() if item.is_dir())
    assert physical_dirs == ["p1", "p1x1"]
    assert observation["probe_dir"].endswith("p1x1")
    assert observation["execution"]["execution_event"]["code"] == "process_exit"
    assert observation["execution"]["execution_event"]["effects"]["script"] == "durable_candidate"


def test_candidate_probe_returns_generated_exception_without_pausing_session(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    workbook = Workbook()
    workbook.active["A1"] = "input"
    workbook.save(workspace / "input.xlsx")
    script = """
import argparse
import shutil
from pathlib import Path

parser = argparse.ArgumentParser()
parser.add_argument('--input', required=True)
parser.add_argument('--output_path_dir', required=True)
args = parser.parse_args()
raise ValueError('bad generated conversion')
shutil.copy(Path(args.input) / 'input.xlsx', Path(args.output_path_dir) / 'output.xlsx')
"""
    session = CandidateProbeSession(
        workspace_root=workspace,
        probe_root=tmp_path / "probe",
        max_executions=2,
        excel_recalculation_mode="off",
    )

    observation = session.execute(script)

    event = observation["execution"]["execution_event"]
    assert observation["accepted"] is True
    assert observation["dispatch_decision"] == "feedback_to_model"
    assert observation["revision_allowed"] is True
    assert observation["remaining_executions"] == 1
    assert session.pending_control_event == {}
    assert event["origin"] == "model_program"
    assert event["model_actionable"] is True
    assert "ValueError: bad generated conversion" in observation["execution"]["stderr_tail"]


def test_service_state_is_atomic_and_stage_aware(tmp_path: Path) -> None:
    state_path = tmp_path / "service-state.json"

    _write_service_state(
        state_path,
        stage="admission_wait",
        side_effects="none",
        active_request_id="request-1",
    )

    state = _read_service_state(state_path)
    assert state["schema_version"] == "tableflow.processing.workbook-service-state.v2"
    assert state["stage"] == "admission_wait"
    assert state["side_effects"] == "none"
    assert state["active_request_id"] == "request-1"
    assert not state_path.with_suffix(".tmp").exists()


def test_service_state_retries_transient_windows_replace_lock(
    tmp_path: Path, monkeypatch,
) -> None:
    state_path = tmp_path / "service-state.json"
    original_replace = Path.replace
    attempts = 0

    def transiently_locked(source: Path, target: Path):
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise PermissionError(5, "transient sharing violation", str(target))
        return original_replace(source, target)

    monkeypatch.setattr(Path, "replace", transiently_locked)
    _write_service_state(state_path, stage="service_ready", side_effects="none")

    assert attempts == 3
    assert _read_service_state(state_path)["stage"] == "service_ready"


def test_session_effects_do_not_downgrade_at_next_request(tmp_path: Path) -> None:
    state_path = tmp_path / "service-state.json"
    _write_service_state(state_path, stage="workbook_operation", side_effects="partial")
    _write_service_state(state_path, stage="service_ready", state="ready", side_effects="none")
    assert _read_service_state(state_path)["effects"]["session"] == "partial"


def test_private_saved_effect_is_normalized_to_durable_candidate(tmp_path: Path) -> None:
    state_path = tmp_path / "service-state.json"
    _write_service_state(
        state_path,
        stage="open",
        side_effects="private_open_workbook",
    )
    _write_service_state(
        state_path,
        stage="workbook_operation",
        side_effects="private_modified_workbook",
    )
    _write_service_state(
        state_path,
        stage="publication",
        side_effects="private_saved_workbook",
    )
    _write_service_state(
        state_path,
        stage="service_ready",
        state="ready",
        side_effects="durable_candidate",
    )

    state = _read_service_state(state_path)
    assert state["effects"] == {
        "request": "durable_candidate",
        "session": "durable_candidate",
        "script": "durable_candidate",
    }


def test_service_not_ready_never_yields_script_environment(tmp_path: Path, monkeypatch) -> None:
    class DeadProcess:
        pid = 999999

        def poll(self):
            return 9

        def wait(self, timeout=None):
            return 9

    monkeypatch.setattr(
        "tableflow.processing.runtime.workbook_service.subprocess.Popen",
        lambda *_args, **_kwargs: DeadProcess(),
    )
    inputs = tmp_path / "inputs"
    outputs = tmp_path / "outputs"
    inputs.mkdir(); outputs.mkdir()
    entered = False
    with pytest.raises(WorkbookServiceStartupError) as captured:
        with workbook_service(inputs, outputs, 1):
            entered = True
    assert entered is False
    assert captured.value.execution_event["effects"]["script"] == "not_started"
    # A dead worker is not cleanup proof.  Startup failure may be retried only
    # after the service owner reports complete cleanup; this fixture has no
    # child cleanup record, so the owner must deny the retry.
    assert captured.value.execution_event["safe_to_retry"] is False
    assert captured.value.execution_event["cause_evidence"]["retry_safety_owner"] == "workbook_service"


def test_infrastructure_interruption_does_not_consume_logical_candidate(
    tmp_path: Path, monkeypatch,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    workbook = Workbook()
    workbook.active["A1"] = "input"
    workbook.save(workspace / "input.xlsx")

    def interrupted(**_kwargs):
        return PythonExecutionResult(
            returncode=124,
            stdout="",
            stderr="timeout",
            command=[],
            output_files=[],
            execution_event={
                "schema_version": "tableflow.processing.execution-event.v2",
                "stage": "python",
                "origin": "unknown",
                "code": "python_timeout",
                "state": "interrupted",
                "termination_kind": "interruption",
                "effects": {"request": "unknown", "session": "unknown", "script": "unknown"},
                "recovery_action": "wait_operator",
                "model_actionable": None,
            },
        )

    monkeypatch.setattr(
        "tableflow.processing.runtime.candidate_probe.run_solution_script",
        interrupted,
    )
    session = CandidateProbeSession(
        workspace_root=workspace,
        probe_root=tmp_path / "probe",
        max_executions=1,
        excel_recalculation_mode="off",
    )
    script = """
import argparse
from pathlib import Path
parser = argparse.ArgumentParser()
parser.add_argument('--input', required=True)
parser.add_argument('--output_path_dir', required=True)
args = parser.parse_args()
Path(args.output_path_dir).mkdir(parents=True, exist_ok=True)
Path(args.output_path_dir, 'output.xlsx').write_bytes(b'candidate')
"""

    first = session.execute(script)
    second = session.execute(script)

    assert first["accepted"] is False
    assert first["logical_candidate_consumed"] is False
    assert first["recovery_status"] == "awaiting_diagnosis"
    # The interruption may have left side effects.  A model revision is not
    # allowed to start another physical process until the owner confirms
    # cleanup; this is distinct from consuming a logical candidate.
    assert second["accepted"] is False
    assert second["reason"] == "execution_blocked_until_cleanup_confirmed"
    assert second["physical_execution_started"] is False
    assert session.executions == []
    # An execution that may have started is never replayed automatically.
    assert len(session.physical_executions) == 1
    assert session.remaining_executions == 1


def test_only_not_started_admission_can_receive_one_persisted_local_retry(
    tmp_path: Path, monkeypatch,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    workbook = Workbook()
    workbook.active["A1"] = "input"
    workbook.save(workspace / "input.xlsx")
    calls = []

    def run(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            return PythonExecutionResult(
                124, "", "timeout", [], [],
                execution_event={
                    "schema_version": "tableflow.processing.execution-event.v2",
                    "stage": "admission_wait",
                    "origin": "unknown",
                    "code": "workbook_service_timeout",
                    "state": "interrupted",
                    "termination_kind": "interruption",
                    "effects": {"request": "none", "session": "none", "script": "not_started"},
                    "recovery_action": "retry_admission",
                    "model_actionable": False,
                    "safe_to_retry": True,
                },
            )
        output = Path(kwargs["output_dir"])
        output.mkdir(parents=True, exist_ok=True)
        artifact = output / "output.xlsx"
        artifact.write_bytes((workspace / "input.xlsx").read_bytes())
        return PythonExecutionResult(
            0, "", "", [], [str(artifact)],
            execution_event={
                "schema_version": "tableflow.processing.execution-event.v2",
                "stage": "python",
                "origin": "model_program",
                "code": "process_exit",
                "state": "completed",
                "termination_kind": "none",
                "effects": {"request": "durable_candidate", "session": "durable_candidate", "script": "durable_candidate"},
                "recovery_action": "none",
                "model_actionable": False,
            },
        )

    monkeypatch.setattr(
        "tableflow.processing.runtime.candidate_probe.run_solution_script", run,
    )
    session = CandidateProbeSession(
        workspace_root=workspace,
        probe_root=tmp_path / "probe",
        max_executions=1,
        excel_recalculation_mode="off",
    )
    script = """
import argparse
from pathlib import Path
parser = argparse.ArgumentParser()
parser.add_argument('--input', required=True)
parser.add_argument('--output_path_dir', required=True)
args = parser.parse_args()
Path(args.output_path_dir, 'output.xlsx').write_bytes(b'candidate')
"""

    observation = session.execute(script)

    assert observation["accepted"] is True
    assert observation["logical_candidate_consumed"] is True
    assert len(calls) == 2
    assert len(session.executions) == 1
    assert len(session.physical_executions) == 2
    assert session.remaining_executions == 0
