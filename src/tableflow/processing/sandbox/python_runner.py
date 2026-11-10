from __future__ import annotations

import json
import ast
import os
import re
import signal
import subprocess
import sys
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Sequence

from ..runtime.execution_events import (
    EVENT_SCHEMA,
    make_execution_event,
    merge_execution_events,
)


_SERVICE_FAILURE_MARKER_RE = re.compile(
    r"\[tableflow_service_failure\s+"
    r"request_id=(?P<request_id>[A-Za-z0-9_.:-]+)\s+"
    r"method=(?P<method>[A-Za-z0-9_.:-]+)\s+"
    r"code=(?P<code>[A-Za-z0-9_.:-]+)\]"
)


def _stderr_proves_generated_python_failure(stderr: str) -> bool:
    """Recognize an explicit generated-code traceback, not a bare exit.

    A non-zero return code is only process evidence.  A traceback naming a
    Python exception (or a parse error) is sufficient to offer model repair,
    provided the service-causality marker is not the observed root cause.
    """

    text = str(stderr or "")
    if not text.strip():
        return False
    if "Traceback (most recent call last):" in text:
        return True
    return bool(
        re.search(
            r"(?m)^\s*(?:SyntaxError|IndentationError|TabError):",
            text,
        )
        and re.search(r"(?m)^\s*File \"[^\"]+\", line \d+", text)
    )


def _service_failure_from_output(
    stderr: str,
    service_failures: list[dict[str, object]],
    service_event: dict[str, object] | None = None,
    *,
    uncaught_event: dict[str, object] | None = None,
) -> dict[str, object] | None:
    """Return a service event proven to belong to the uncaught exit.

    ``stderr`` is an output stream, not an exception boundary: generated code
    may catch and print a service exception and then fail for another reason.
    Only the private event written by the child interpreter's uncaught
    exception hook is eligible to establish causality.  The stderr argument is
    retained for compatibility with callers and deliberately not consulted.
    """

    del stderr
    if not isinstance(uncaught_event, dict):
        return None
    traceback_text = uncaught_event.get("traceback")
    if not isinstance(traceback_text, str) or not traceback_text.strip():
        return None
    primary = uncaught_event.get("primary_exception_message")
    # New events identify the final exception, not its cleanup notes. Historical
    # traces remain readable, but remove the facade's explicit cleanup notes.
    causal_text = primary if isinstance(primary, str) else traceback_text.split(
        "Workbook cleanup failed after", 1
    )[0]
    markers = list(_SERVICE_FAILURE_MARKER_RE.finditer(causal_text))
    if not markers:
        return None
    marker = markers[-1].groupdict()
    candidates = [*service_failures]
    if isinstance(service_event, dict) and service_event:
        candidates.append(service_event)
    for raw in reversed(candidates):
        event = dict(raw)
        evidence = event.get("cause_evidence")
        evidence = dict(evidence) if isinstance(evidence, dict) else {}
        request_id = str(
            event.get("active_request_id")
            or evidence.get("request_id")
            or ""
        )
        method = str(
            event.get("active_method")
            or evidence.get("method")
            or ""
        )
        code = str(event.get("code") or "")
        if (
            request_id != marker["request_id"]
            or method != marker["method"]
            or code != marker["code"]
            or event.get("state") not in {"failed", "interrupted"}
        ):
            continue
        evidence.update({
            "caused_program_exit": True,
            "causal_relation": "caused_program_exit",
            "client_observed_failure_marker": True,
            "program_request_id": marker["request_id"],
        })
        event["cause_evidence"] = evidence
        event["causal_relation"] = "caused_program_exit"
        return event
    return None


def _classify_program_failure(
    event: dict[str, object],
    stderr: str,
    *,
    service_causality_proven: bool = False,
    uncaught_event: dict[str, object] | None = None,
) -> dict[str, object]:
    """Attach only evidence-backed responsibility to a process event."""

    result = dict(event)
    if result.get("state") != "failed" or service_causality_proven:
        return result
    evidence = dict(result.get("cause_evidence") or {})
    evidence["stderr_present"] = bool(str(stderr or "").strip())
    uncaught_traceback = (
        uncaught_event.get("traceback")
        if isinstance(uncaught_event, dict)
        else None
    )
    traceback_source = (
        str(uncaught_traceback)
        if isinstance(uncaught_traceback, str) and uncaught_traceback.strip()
        else str(stderr or "")
    )
    evidence["uncaught_exception_captured"] = bool(
        isinstance(uncaught_event, dict)
        and isinstance(uncaught_traceback, str)
        and uncaught_traceback.strip()
    )
    evidence["stderr_classification"] = (
        "python_traceback"
        if _stderr_proves_generated_python_failure(traceback_source)
        else "text_or_unknown"
    )
    # argparse intentionally exits without a traceback. Only its full usage +
    # error signature for the generated entrypoint is a repairable CLI error;
    # a bare exit(2), native crash, or printed arbitrary text remains unknown.
    argparse_failure = bool(
        evidence.get("returncode", result.get("returncode")) == 2
        and re.search(r"(?m)^usage: (?:model_program|program|solution|c)\.py\b", str(stderr))
        and re.search(r"(?m)^(?:model_program|program|solution|c)\.py: error: .+", str(stderr))
    )
    if argparse_failure:
        evidence["stderr_classification"] = "generated_entrypoint_argparse_error"
    result["cause_evidence"] = evidence
    if _stderr_proves_generated_python_failure(traceback_source) or argparse_failure:
        result["origin"] = "model_program"
        result["model_actionable"] = True
    else:
        # A bare/non-structured non-zero exit is not enough to assign blame.
        result["origin"] = "unknown"
        result["model_actionable"] = None
    return result


def _read_uncaught_event(path: Path) -> dict[str, object] | None:
    """Read the child interpreter's private uncaught-exception boundary."""

    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    traceback_text = payload.get("traceback")
    if not isinstance(traceback_text, str) or not traceback_text.strip():
        return None
    # The hook already bounds this field. Bound again at the trust boundary so
    # a custom child hook cannot inflate the parent process memory.
    result = {
        "schema_version": str(payload.get("schema_version") or ""),
        "exception_type": str(payload.get("exception_type") or ""),
        "traceback": traceback_text[-20_000:],
        "pid": payload.get("pid"),
    }
    if isinstance(payload.get("primary_exception_message"), str):
        result["primary_exception_message"] = payload["primary_exception_message"][-8000:]
    return result


def _apply_service_owner_facts(
    event: dict[str, object],
    service_event: dict[str, object] | None,
) -> dict[str, object]:
    """Apply explicit cleanup ownership facts without inferring them."""

    result = dict(event)
    if not isinstance(service_event, dict) or not service_event:
        return result
    owner_cleanup = service_event.get("owner_cleanup")
    if not isinstance(owner_cleanup, dict):
        return result
    evidence = dict(result.get("cause_evidence") or {})
    evidence["retry_safety_owner"] = "workbook_service"
    evidence["retry_safety_confirmed"] = owner_cleanup.get("complete") is True
    result["cause_evidence"] = evidence
    if owner_cleanup.get("complete") is True:
        result["safe_to_retry"] = True
    elif owner_cleanup.get("complete") is False:
        result["safe_to_retry"] = False
    else:
        result["safe_to_retry"] = None
    return result


@dataclass
class PythonExecutionResult:
    returncode: int
    stdout: str
    stderr: str
    command: list[str]
    output_files: list[str]
    workbook_operations: dict = field(default_factory=dict)
    # Private, bounded execution facts.  This is deliberately separate from
    # stdout/stderr so a timeout or partial write cannot be inferred from text.
    # It is appended after the existing fields to preserve positional callers.
    execution_event: dict[str, object] = field(default_factory=dict)
    # Paths and byte counts are private audit evidence.  Candidate receipts
    # expose only bounded tails and capture completeness, never these paths.
    execution_evidence: dict[str, object] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.returncode == 0

    def to_dict(self) -> dict[str, object]:
        return {**asdict(self), "ok": self.ok}


def _execution_event(
    *,
    code: str,
    state: str,
    origin: str,
    recovery: str,
    elapsed_seconds: float,
    timeout_seconds: int,
    side_effects: str = "unknown",
    stage: str = "python",
    model_actionable: bool | None = None,
    cause_evidence: dict[str, object] | None = None,
    termination_kind: str | None = None,
    safe_to_retry: bool | None = None,
) -> dict[str, object]:
    """Build a small, stable event record for private runtime evidence.

    The event intentionally contains no paths, hashes, prompt text, or
    workbook semantics.  Those belong in the candidate manifest, not in
    model-facing observations.
    """

    script_effect = {
        "none": "not_started",
        "private_partial": "started_unknown",
        "durable_candidate": "durable_candidate",
    }.get(side_effects, "unknown")
    event: dict[str, object] = make_execution_event(
        stage=stage,
        code=code,
        state=state,
        origin=origin,
        model_actionable=model_actionable,
        termination_kind=(
            termination_kind
            if termination_kind is not None
            else "none" if state == "completed" else "interruption"
        ),
        cause_evidence=cause_evidence,
        effects={"request": side_effects, "session": "unknown", "script": script_effect},
        recovery_action=recovery,
        safe_to_retry=safe_to_retry,
        elapsed_seconds=round(max(0.0, float(elapsed_seconds)), 3),
        timeout_seconds=max(1, int(timeout_seconds)),
    )
    # Compatibility mirrors for historical private readers. New control flow
    # consumes effects/recovery_action only.
    event["side_effects"] = side_effects
    event["recovery"] = recovery
    return event


def _with_execution_event(
    completed: subprocess.CompletedProcess[str],
    event: dict[str, object],
) -> subprocess.CompletedProcess[str]:
    """Attach runtime facts without changing the public subprocess shape."""

    setattr(completed, "execution_event", event)
    return completed


def _terminate_process_tree(process: subprocess.Popen[str]) -> None:
    """Stop only the process group created for this solution invocation."""

    if process.poll() is not None:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass
    else:
        try:
            os.killpg(os.getpgid(process.pid), signal.SIGTERM)
        except (OSError, ProcessLookupError):
            pass
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        try:
            process.kill()
        except OSError:
            pass
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass


def _legacy_file_list_retry_warranted(
    completed: subprocess.CompletedProcess[str],
    input_root: Path,
) -> bool:
    """Retry only a deterministic directory-versus-file ABI mismatch."""

    if completed.returncode in {0, 124}:
        return False
    error = f"{completed.stdout}\n{completed.stderr}".casefold()
    normalized_root = str(input_root).replace("\\", "/").casefold()
    normalized_error = error.replace("\\", "/")
    directory_error = any(
        marker in error
        for marker in (
            "isadirectoryerror",
            "is a directory",
        )
    )
    windows_directory_error = bool(
        "permissionerror" in error
        and "[errno 13]" in error
        and (
            normalized_root in normalized_error
            or "args.input" in error
        )
    )
    # ``openpyxl.load_workbook(<directory>)`` raises InvalidFileException
    # rather than IsADirectoryError on some Windows/Python combinations.
    # The input contract is still directory-based; this branch only permits
    # the legacy file ABI compatibility attempt when the failure explicitly
    # names the workbook reader and the workspace contains one workbook.
    openpyxl_directory_error = _openpyxl_directory_error(completed, input_root)
    return directory_error or windows_directory_error or openpyxl_directory_error


def _single_workbook_inputs(input_root: Path) -> list[Path]:
    """Return the only safe legacy-ABI candidates, without guessing inputs.

    A compatibility retry must never choose among multiple workbooks.  The
    canonical contract remains a directory plus an explicit local filename;
    this helper is used only after a generated program has already failed by
    passing that directory to a workbook reader.
    """

    try:
        files = [path for path in input_root.iterdir() if path.is_file()]
    except OSError:
        return []
    return sorted(
        (
            path
            for path in files
            if path.suffix.casefold() in {".xlsx", ".xlsm", ".xltx", ".xltm"}
        ),
        key=lambda path: path.name.casefold(),
    )


def _openpyxl_directory_error(
    completed: subprocess.CompletedProcess[str],
    input_root: Path,
) -> bool:
    """Recognize only the single-workbook openpyxl directory mismatch."""

    error = f"{completed.stdout}\n{completed.stderr}".casefold()
    # ``InvalidFileException`` is also raised for a genuinely corrupt or
    # unsupported workbook.  A compatibility retry is justified only when
    # the sole workbook is itself a valid OOXML archive; otherwise preserve
    # the original model-program failure without spending another execution.
    candidates = _single_workbook_inputs(input_root)
    if len(candidates) != 1:
        return False
    try:
        import zipfile

        valid_workbook_archive = zipfile.is_zipfile(candidates[0])
    except OSError:
        valid_workbook_archive = False
    return (
        completed.returncode not in {0, 124}
        and ("invalidfileexception" in error or "openpyxl does not support" in error)
        and valid_workbook_archive
    )


def run_solution_script(
    *,
    script_path: str | Path,
    input_dir: str | Path,
    output_dir: str | Path,
    timeout_sec: int,
    total_timeout_sec: int | None = None,
    sandbox_enabled: bool = True,
    workbook_recalculation_mode: str = "off",
    task_excel_host=None,
) -> PythonExecutionResult:
    from ..runtime.workbook_structure import StructurePlanError, structure_plan_from_script, prepared_structure_inputs

    script = Path(script_path).resolve()
    try:
        source = script.read_text(encoding="utf-8-sig")
        plan = structure_plan_from_script(source)
        tree = ast.parse(source)
    except (OSError, ValueError, SyntaxError) as exc:
        syntax_error = isinstance(exc, (SyntaxError, StructurePlanError))
        return PythonExecutionResult(
            1,
            "",
            f"Script preparation failed: {exc}",
            [],
            [],
            execution_event=_execution_event(
                code="script_preparation_failed",
                state="failed",
                origin="model_program" if syntax_error else "harness",
                recovery="none",
                elapsed_seconds=0.0,
                timeout_seconds=timeout_sec,
                side_effects="none",
                model_actionable=True if syntax_error else False,
            ),
        )
    # Direct final_script may use the very same documented task helper as
    # run_python. Adapt it once, AFTER original-source structure validation.
    # Already adapted candidates are not wrapped or physically executed twice.
    uses_task_helper = any(
        (isinstance(node, ast.ImportFrom) and node.module == "tableflow_task")
        or (isinstance(node, ast.Import) and any(a.name == "tableflow_task" for a in node.names))
        for node in ast.walk(tree)
    )
    if uses_task_helper and "TABLEFLOW_CORE_PROGRAM_ADAPTER:" not in source:
        from ..runtime.program_adapter import write_adapter_files
        script, _ = write_adapter_files(script.parent / ".t" / ("adapter-" + uuid.uuid4().hex[:8]), source)
    if not plan:
        return _run_prepared_solution_script(
            script_path=script, input_dir=input_dir, output_dir=output_dir,
            timeout_sec=timeout_sec, sandbox_enabled=sandbox_enabled,
            total_timeout_sec=total_timeout_sec,
            workbook_recalculation_mode=workbook_recalculation_mode,
            **({'task_excel_host':task_excel_host} if task_excel_host is not None else {}),
        )
    try:
        with prepared_structure_inputs(Path(input_dir).resolve(), plan, timeout_sec=timeout_sec) as prepared:
            result = _run_prepared_solution_script(
                script_path=script, input_dir=prepared, output_dir=output_dir,
                timeout_sec=timeout_sec, sandbox_enabled=sandbox_enabled, structure_prepared=True,
                total_timeout_sec=total_timeout_sec,
                workbook_recalculation_mode=workbook_recalculation_mode,
                **({'task_excel_host':task_excel_host} if task_excel_host is not None else {}),
            )
            result.stdout = ("[native_structure] Applied declared row/column edits to an input copy; "
                             "script coordinates refer to that edited copy.\n" + result.stdout)
            return result
    except (OSError, ValueError, RuntimeError) as exc:
        return PythonExecutionResult(
            1,
            "",
            f"Structure preparation failed: {exc}",
            [],
            [],
            execution_event=getattr(exc, "execution_event", None) or _execution_event(
                code="structure_preparation_failed",
                state="failed",
                origin="model_program" if isinstance(exc, StructurePlanError) else "harness",
                recovery="none",
                elapsed_seconds=0.0,
                timeout_seconds=timeout_sec,
                side_effects="none",
                model_actionable=isinstance(exc, StructurePlanError),
            ),
        )


def replay_structure_script(script_path: str | Path) -> None:
    """Standalone CLI entry used only by scripts declaring structural edits."""
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--input", required=True)
    parser.add_argument("--output_path_dir", required=True)
    args = parser.parse_args()
    result = run_solution_script(script_path=script_path, input_dir=args.input,
                                 output_dir=args.output_path_dir, timeout_sec=300)
    print(result.stdout, end="")
    print(result.stderr, end="", file=sys.stderr)
    raise SystemExit(result.returncode)


def _run_prepared_solution_script(
    *, script_path: str | Path, input_dir: str | Path, output_dir: str | Path,
    timeout_sec: int, sandbox_enabled: bool = True, structure_prepared: bool = False,
    total_timeout_sec: int | None = None,
    workbook_recalculation_mode: str = "off",
    task_excel_host=None,
) -> PythonExecutionResult:
    # Opt-in by an explicit SDK import, never by interpreting the task.
    import ast
    tree = ast.parse(Path(script_path).read_text(encoding='utf-8-sig'))
    from ..runtime.workbook_structure import uses_workbook_api
    native = uses_workbook_api(tree)
    kwargs = dict(script_path=script_path, input_dir=input_dir, output_dir=output_dir,
                  timeout_sec=timeout_sec, sandbox_enabled=sandbox_enabled, structure_prepared=structure_prepared,
                  total_timeout_sec=total_timeout_sec,
                  workbook_recalculation_mode=workbook_recalculation_mode)
    if not native:
        return _run_prepared_solution_inner(**kwargs)
    if structure_prepared:
        return PythonExecutionResult(
            1,
            "",
            "Do not combine legacy structure preparation with workbook sessions",
            [],
            [],
            execution_event=_execution_event(
                code="incompatible_structure_modes",
                state="failed",
                origin="model_program",
                recovery="none",
                elapsed_seconds=0.0,
                timeout_seconds=timeout_sec,
                side_effects="none",
                model_actionable=True,
            ),
        )
    from ..runtime.workbook_service import WorkbookServiceStartupError, workbook_service
    output = Path(output_dir).resolve(); output.mkdir(parents=True, exist_ok=True)
    (output.parent / '.t').mkdir(exist_ok=True)
    # The executor knows the exact prepared script and its sandbox write root.
    # Bind only its tableflow_task scratch; never infer a sibling task/adapter.
    service_kwargs = {"scratch_root": Path(script_path).resolve().parent / '.t' / 'scratch'}
    if task_excel_host is not None:
        service_kwargs['task_excel_host'] = task_excel_host
    if str(workbook_recalculation_mode or "off").strip().casefold() != "off":
        service_kwargs["excel_recalculation_mode"] = workbook_recalculation_mode
    try:
        with workbook_service(Path(input_dir).resolve(), output, timeout_sec, **service_kwargs) as (service_env, records):
            result = _run_prepared_solution_inner(**kwargs, service_env=service_env)
    except WorkbookServiceStartupError as exc:
        return PythonExecutionResult(
            returncode=125,
            stdout="",
            stderr="Workbook service did not become ready; generated script was not started.",
            command=[],
            output_files=[],
            execution_event=dict(exc.execution_event),
        )
    service_event = records.pop("__service_execution__", {})
    service_failures = records.pop("__service_failures__", [])
    if not isinstance(service_failures, list):
        service_failures = []
    scratch_drafts = records.pop('__scratch_drafts__', [])
    if scratch_drafts:
        result.execution_evidence = {
            **(getattr(result, 'execution_evidence', None) or {}),
            'native_scratch_drafts': [
                {key: draft.get(key) for key in ('path', 'source', 'sha256', 'workbook_version')}
                for draft in scratch_drafts
            ],
        }
    _finalize_native_drafts(records, output)
    if service_failures:
        records["__service_failures__"] = service_failures
    result.workbook_operations = records
    if isinstance(service_event, dict) and service_event:
        service_state = str(service_event.get("state") or "")
        uncaught_event = (
            (getattr(result, "execution_evidence", {}) or {}).get(
                "uncaught_event"
            )
        )
        correlated_failure = _service_failure_from_output(
            result.stderr,
            [item for item in service_failures if isinstance(item, dict)],
            service_event if service_state in {"failed", "interrupted"} else None,
            uncaught_event=uncaught_event,
        )
        if correlated_failure is not None:
            # Carry the owner's cleanup proof onto the durable request event;
            # the causal marker itself came from the generated client and was
            # matched against the service's request identity.
            correlated_failure["owner_cleanup"] = service_event.get("owner_cleanup")
            correlated_failure["safe_to_retry"] = service_event.get("safe_to_retry")
            result.execution_event = merge_execution_events(
                result.execution_event,
                correlated_failure,
            )
        elif service_state in {"failed", "interrupted"}:
            # No process-visible marker means causality is unproven.  The
            # service event can still control an unknown process failure, but
            # it is never promoted to a generated-code cause merely because
            # it happened later.
            result.execution_event = merge_execution_events(
                result.execution_event,
                service_event,
            )
        elif service_failures:
            # A caught service error may be followed by a successful request
            # or an unrelated script error. Preserve it as audit context only.
            result.execution_event.setdefault("related_events", []).extend(
                item for item in service_failures if isinstance(item, dict)
            )
        # Preserve the program's causal error when a later close/COM failure
        # merely happens during cleanup.  A service event may supersede it
        # only with explicit evidence that it caused the process exit.
        if service_state not in {"failed", "interrupted"}:
            result.execution_event["workbook_service"] = {
                key: value
                for key, value in service_event.items()
                if key not in {"updated_monotonic"}
            }
        result.execution_event = _apply_service_owner_facts(
            result.execution_event,
            service_event,
        )
    return result


def _finalize_native_drafts(records: dict, output: Path) -> None:
    """Bind native receipts to the script's final bytes, without executing again.

    Closing a native session saves a private draft, not an immutable candidate.
    Python may subsequently edit that draft after Excel released its handle.
    Native events remain history, but cached state/calculation cannot describe
    changed bytes. CandidateProbe still owns readability, input preservation,
    formula checks and final publication; this function never makes a failed
    script successful or treats a missing output as a valid candidate.
    """
    import hashlib

    for name, record in records.items():
        artifact = output / name
        saved_sha = record.get("sha256")
        try:
            final_sha = hashlib.sha256(artifact.read_bytes()).hexdigest()
        except OSError:
            final_sha = None
        if saved_sha and final_sha == saved_sha:
            continue
        # Keep historical evidence private. None of these stale fields may be
        # reused as a current-candidate receipt, even if output is later copied.
        record["native_session_snapshot"] = {
            key: record.get(key)
            for key in ("sha256", "workbook_version", "workbook_revision", "state",
                        "excel_recalculation", "read_calculation_barriers")
        }
        record.update({
            "sha256": final_sha,
            "workbook_version": "script_final",
            "workbook_revision": None,
            "finalization": {
                "status": "draft_revised" if final_sha else "draft_unavailable",
                "native_events_complete_for_final_artifact": False,
            },
            "state": {
                "status": "unavailable", "objects": [],
                "reason": "draft_changed_after_native_close",
                "version_bound_to": "script_final",
            },
            "excel_recalculation": {
                "status": "stale", "calculated_values": [],
                "reason": "draft_changed_after_native_close",
            },
            "read_calculation_barriers": [],
        })


def _run_prepared_solution_inner(
    *, script_path: str | Path, input_dir: str | Path, output_dir: str | Path,
    timeout_sec: int, sandbox_enabled: bool = True, structure_prepared: bool = False,
    total_timeout_sec: int | None = None,
    service_env: dict | None = None,
    workbook_recalculation_mode: str = "off",
) -> PythonExecutionResult:
    invocation_started = time.monotonic()
    script = Path(script_path).resolve()
    input_root = Path(input_dir).resolve()
    output = Path(output_dir).resolve()
    output.mkdir(parents=True, exist_ok=True)
    command = [
        sys.executable,
        str(script),
        "--input",
        str(input_root),
        "--output_path_dir",
        str(output),
    ]
    env = _execution_environment(
        script=script,
        input_root=input_root,
        output_root=output,
        sandbox_enabled=sandbox_enabled,
    )
    # ``stderr`` can contain caught-and-printed exceptions.  The child
    # interpreter writes a private record only from ``sys.excepthook`` so the
    # parent can distinguish the final uncaught exception from old log text.
    # The script-local temporary root is already an authorized sandbox write
    # root.  Keeping evidence there also works when a caller's output folder
    # is outside the script workspace.
    uncaught_root = Path(script_path).resolve().parent / ".t"
    uncaught_root.mkdir(parents=True, exist_ok=True)
    execution_dir = output.parent / "exec"
    # Give every physical invocation a private event identity.  Reusing one
    # fixed path would allow a previous run's uncaught exception to be
    # mistaken for evidence about a later clean exit.
    uncaught_event_path = uncaught_root / f"uncaught-{uuid.uuid4().hex}.json"
    env["DF_PROCESSING_UNCAUGHT_EVENT_PATH"] = str(uncaught_event_path)
    if structure_prepared:
        env["DF_PROCESSING_STRUCTURE_PREPARED"] = "1"
    if service_env:
        env.update(service_env)
        env['PYTHONPATH'] = str(Path(__file__).resolve().parent)
        if sandbox_enabled and service_env.get('DF_WORKBOOK_MAILBOX'):
            # The service owns its mailbox beneath the output workspace; the
            # script may live elsewhere (saved-script replay/public SDK use).
            # Grant only this parent-created IPC directory, never its parent
            # or arbitrary directories requested by generated code.
            mailbox = str(Path(service_env['DF_WORKBOOK_MAILBOX']).resolve())
            for key in ('DF_PROCESSING_SANDBOX_READ_ROOTS', 'DF_PROCESSING_SANDBOX_WRITE_ROOTS'):
                roots = json.loads(env[key])
                env[key] = json.dumps(list(dict.fromkeys([*roots, mailbox])))
    completed = _run_command(
        command,
        cwd=script.parent,
        env=env,
        timeout_sec=timeout_sec,
        total_timeout_sec=total_timeout_sec,
        controlled_wait_state_path=(
            Path(service_env["DF_WORKBOOK_STATE_PATH"])
            if service_env and service_env.get("DF_WORKBOOK_STATE_PATH")
            else None
        ),
        execution_dir=execution_dir,
    )
    uncaught_event = _read_uncaught_event(uncaught_event_path)
    if uncaught_event is not None:
        execution_evidence = dict(
            getattr(completed, "execution_evidence", {}) or {}
        )
        execution_evidence["uncaught_event"] = uncaught_event
        execution_evidence["uncaught_event_file"] = str(uncaught_event_path)
        setattr(completed, "execution_evidence", execution_evidence)
    output_files = [str(path) for path in output.rglob("*") if path.is_file()]
    execution_events: list[dict[str, object]] = [
        dict(getattr(completed, "execution_event", {}))
    ]
    input_compatibility_evidence: dict[str, object] | None = None
    if (
        not output_files
        and _legacy_file_list_retry_warranted(completed, input_root)
        and (total_timeout_sec is None or time.monotonic() - invocation_started < total_timeout_sec)
    ):
        # A direct ``openpyxl.load_workbook(args.input)`` mistake is safe to
        # bridge only when the workspace has exactly one workbook.  For all
        # other legacy list failures retain the historical file-list retry.
        if _openpyxl_directory_error(completed, input_root):
            file_inputs = _single_workbook_inputs(input_root)
            compatibility_kind = "single_workbook_file"
        else:
            file_inputs = sorted(path for path in input_root.iterdir() if path.is_file())
            compatibility_kind = "legacy_file_list"
        if file_inputs:
            legacy_uncaught_path = (
                uncaught_root / f"uncaught-{uuid.uuid4().hex}-legacy.json"
            )
            legacy_command = [
                sys.executable,
                str(script),
                "--input",
                *[str(path) for path in file_inputs],
                "--output_path_dir",
                str(output),
            ]
            legacy_completed = _run_command(
                legacy_command,
                cwd=script.parent,
                env={
                    **env,
                    "DF_PROCESSING_UNCAUGHT_EVENT_PATH": str(legacy_uncaught_path),
                },
                timeout_sec=timeout_sec,
                total_timeout_sec=(
                    max(0.0, total_timeout_sec - (time.monotonic() - invocation_started))
                    if total_timeout_sec is not None else None
                ),
                controlled_wait_state_path=(
                    Path(service_env["DF_WORKBOOK_STATE_PATH"])
                    if service_env and service_env.get("DF_WORKBOOK_STATE_PATH") else None
                ),
                execution_dir=output.parent / "exec-legacy",
            )
            legacy_uncaught_event = _read_uncaught_event(legacy_uncaught_path)
            if legacy_uncaught_event is not None:
                legacy_evidence = dict(
                    getattr(legacy_completed, "execution_evidence", {}) or {}
                )
                legacy_evidence["uncaught_event"] = legacy_uncaught_event
                legacy_evidence["uncaught_event_file"] = str(legacy_uncaught_path)
                setattr(legacy_completed, "execution_evidence", legacy_evidence)
            canonical_evidence = getattr(completed, "execution_evidence", {})
            legacy_evidence = getattr(legacy_completed, "execution_evidence", {})
            legacy_evidence = dict(legacy_evidence)
            legacy_evidence["input_compatibility"] = {
                "kind": compatibility_kind,
                "canonical_input_kind": "directory",
                "selected_workbook": file_inputs[0].name
                if compatibility_kind == "single_workbook_file"
                else None,
                "contract_preserved": True,
            }
            input_compatibility_evidence = dict(legacy_evidence["input_compatibility"])
            setattr(legacy_completed, "execution_evidence", legacy_evidence)
            execution_events.append(
                dict(getattr(legacy_completed, "execution_event", {}))
            )
            legacy_output_files = [str(path) for path in output.rglob("*") if path.is_file()]
            if legacy_completed.returncode == 0 or legacy_output_files:
                completed = legacy_completed
                command = legacy_command
                output_files = legacy_output_files
            else:
                # Preserve the canonical directory ABI as the primary command,
                # but do not hide a real workbook-processing failure reached by
                # the supported file-list compatibility path.  Both traces are
                # factual execution feedback and their labels prevent the model
                # from mistaking the compatibility failure for the canonical
                # invocation contract.
                completed = subprocess.CompletedProcess(
                    args=command,
                    returncode=completed.returncode,
                    stdout=(
                        f"[canonical_directory_input]\n{completed.stdout}\n"
                        "[file_list_compatibility]\n"
                        f"{legacy_completed.stdout}"
                    ).strip(),
                    stderr=(
                        f"[canonical_directory_input]\n{completed.stderr}\n"
                        "[file_list_compatibility]\n"
                        f"{legacy_completed.stderr}"
                    ).strip(),
                )
                combined_event = {
                    **execution_events[0],
                    "code": "canonical_and_compatibility_failed",
                    "state": "failed",
                    "side_effects": "private_partial"
                    if output_files
                    else "none",
                    "attempts": execution_events,
                }
                _with_execution_event(completed, combined_event)
                combined_evidence = {
                    "attempts": [canonical_evidence, legacy_evidence],
                }
                # Only the final compatibility invocation may establish the
                # uncaught-exception boundary for this combined failure.  Do
                # not carry a canonical attempt's event across the retry.
                if isinstance(legacy_evidence.get("uncaught_event"), dict):
                    combined_evidence["uncaught_event"] = legacy_evidence[
                        "uncaught_event"
                    ]
                    combined_evidence["uncaught_event_file"] = legacy_evidence.get(
                        "uncaught_event_file"
                    )
                setattr(completed, "execution_evidence", combined_evidence)
    execution_event = dict(getattr(completed, "execution_event", {}))
    execution_event.setdefault("schema_version", EVENT_SCHEMA)
    execution_event.setdefault("stage", "python")
    execution_event = _classify_program_failure(
        execution_event,
        completed.stderr,
        uncaught_event=(
            (getattr(completed, "execution_evidence", {}) or {}).get(
                "uncaught_event"
            )
        ),
    )
    execution_event["artifact_available"] = bool(output_files)
    if completed.returncode == 0 and output_files:
        execution_event["side_effects"] = "durable_candidate"
        execution_event["effects"] = {
            "request": "durable_candidate",
            "session": "durable_candidate",
            "script": "durable_candidate",
        }
    elif completed.returncode != 0 and output_files:
        execution_event["side_effects"] = "private_partial"
        execution_event["effects"] = {
            "request": "private_partial",
            "session": "unknown",
            "script": "started_unknown",
        }
    elif completed.returncode != 0:
        # An empty output directory does not prove that an already-started
        # script had no filesystem or external effects.
        execution_event.setdefault("side_effects", "unknown")
    else:
        execution_event.setdefault("side_effects", "unknown")
    if (
        not service_env
        and execution_event.get("state") in {"failed", "interrupted"}
        and execution_event.get("safe_to_retry") is None
    ):
        # This runner owns a fully isolated pure-Python process when no
        # workbook service is present.  It can confirm process termination (or
        # that preparation never started), but it must not derive safety from
        # the return code itself.
        evidence = dict(execution_event.get("cause_evidence") or {})
        started = evidence.get("process_started") is True
        terminated = evidence.get("process_terminated") is True
        safety_confirmed = (terminated if started else True)
        execution_event["safe_to_retry"] = bool(safety_confirmed)
        evidence["retry_safety_owner"] = "python_runner"
        evidence["retry_safety_confirmed"] = bool(safety_confirmed)
        execution_event["cause_evidence"] = evidence
    if len(execution_events) > 1 and "attempts" not in execution_event:
        execution_event["attempts"] = execution_events
    execution_evidence = dict(
        getattr(completed, "execution_evidence", {}) or {}
    )
    if len(execution_events) > 1:
        execution_evidence.setdefault("attempts", execution_events)
    if input_compatibility_evidence is not None:
        execution_evidence["input_compatibility"] = input_compatibility_evidence
    return PythonExecutionResult(
        returncode=completed.returncode,
        stdout=completed.stdout[-20000:],
        stderr=completed.stderr[-20000:],
        command=command,
        output_files=output_files,
        execution_event=execution_event,
        execution_evidence=execution_evidence,
    )


def _execution_environment(
    *,
    script: Path,
    input_root: Path,
    output_root: Path,
    sandbox_enabled: bool,
) -> dict[str, str]:
    """Return a deterministic, credential-free environment for generated code."""

    passthrough = {
        "COMSPEC",
        "PATH",
        "PATHEXT",
        "SYSTEMDRIVE",
        "SYSTEMROOT",
        "WINDIR",
        "LANG",
        "LC_ALL",
    }
    env = {
        key: value
        for key, value in os.environ.items()
        if key.upper() in passthrough and isinstance(value, str)
    }
    env.update(
        {
            "PYTHONHASHSEED": "0",
            "PYTHONIOENCODING": "utf-8",
            "PYTHONUTF8": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
    )
    if not sandbox_enabled:
        return env

    # Windows limits directory creation below the nominal 260-character file
    # boundary. Caller run roots can already be deep, so keep this
    # private component short instead of turning a completed generation into a
    # post-generation WinError 206.
    temporary_root = script.parent / ".t"
    temporary_root.mkdir(parents=True, exist_ok=True)
    bootstrap_root = Path(__file__).resolve().parent
    import_roots = [
        Path(item).resolve()
        for item in sys.path
        if item and Path(item).exists()
    ]
    read_roots = list(
        dict.fromkeys(
            [
                script.parent,
                input_root,
                output_root,
                temporary_root,
                bootstrap_root,
                Path(sys.executable).resolve().parent,
                *import_roots,
            ]
        )
    )
    env.update(
        {
            "DF_PROCESSING_SANDBOX_ACTIVE": "1",
            "TABLEFLOW_READ_ACCELERATION": os.environ.get("TABLEFLOW_READ_ACCELERATION", "1"),
            "DF_PROCESSING_SANDBOX_READ_ROOTS": json.dumps(
                [str(path) for path in read_roots], ensure_ascii=False
            ),
            "DF_PROCESSING_SANDBOX_WRITE_ROOTS": json.dumps(
                [str(output_root), str(temporary_root)], ensure_ascii=False
            ),
            "PYTHONPATH": str(bootstrap_root),
            "TEMP": str(temporary_root),
            "TMP": str(temporary_root),
        }
    )
    return env


def _read_capture_tail(path: Path, max_bytes: int = 20_000) -> tuple[str, int, bool]:
    """Read a bounded UTF-8 tail from a durable process stream."""

    try:
        size = int(path.stat().st_size)
        with path.open("rb") as stream:
            if size > max_bytes:
                stream.seek(-max_bytes, os.SEEK_END)
            raw = stream.read(max_bytes)
        return raw.decode("utf-8", errors="replace"), size, size > max_bytes
    except OSError as exc:
        return f"Unable to read captured process output: {type(exc).__name__}: {exc}", 0, False


def run_workspace_python(
    *, script_path: Path, workspace_root: Path, execution_dir: Path,
    timeout_sec: int, total_timeout_sec: float | None = None,
    native_enabled: bool = False, service_env: dict | None = None,
    task_excel_host=None,
) -> subprocess.CompletedProcess[str]:
    """Run ordinary Python using the same capture, timeout and policy primitives.

    Unlike run_solution_script this does not prepare candidates, recalculate or
    inspect workbooks. File state persists; a failed program may have written
    partial output. The process-local policy is not an OS container.
    """
    import sysconfig
    script, root = Path(script_path).resolve(), Path(workspace_root).resolve()
    if not script.is_file() or not script.is_relative_to(root / 'work'):
        raise ValueError('Python scripts must be files in this task work/ directory')
    # Check the actual current source, including a script changed since last use.
    tree = ast.parse(script.read_text(encoding='utf-8-sig'), filename=str(script))
    from ..runtime.workbook_structure import uses_workbook_api
    if uses_workbook_api(tree) and service_env is None:
        if not native_enabled:
            execution_dir.mkdir(parents=True, exist_ok=True)
            message = 'Native Python facade is not enabled in this execution environment. Use table_native when registered; ordinary Python remains available.'
            (execution_dir / 'stdout.log').write_text('', encoding='utf-8')
            (execution_dir / 'stderr.log').write_text(message, encoding='utf-8')
            completed = subprocess.CompletedProcess([sys.executable,str(script)],125,'',message)
            completed.execution_event = {'code':'native_unavailable','origin':'infrastructure',
                'model_actionable':False,'state':'failed','side_effects':'none'}
            return completed
        from ..runtime.workbook_service import workbook_service, WorkbookServiceStartupError
        records = {}
        try:
            with workbook_service(root / 'input', root / 'output', timeout_sec,
                    scratch_root=root / 'work', excel_recalculation_mode='off',
                    **({'task_excel_host':task_excel_host} if task_excel_host is not None else {})) as (native_env, records):
                completed = run_workspace_python(script_path=script,workspace_root=root,
                    execution_dir=execution_dir,timeout_sec=timeout_sec,
                    total_timeout_sec=total_timeout_sec,service_env=native_env)
        except WorkbookServiceStartupError as exc:
            execution_dir.mkdir(parents=True, exist_ok=True)
            (execution_dir / 'stdout.log').write_text('', encoding='utf-8')
            (execution_dir / 'stderr.log').write_text('Native service startup failed; model code was not executed.', encoding='utf-8')
            completed = subprocess.CompletedProcess([sys.executable,str(script)],125,'','Native service startup failed')
            completed.execution_event = dict(exc.execution_event)
            return completed
        owner_event = records.get('__service_execution__', {})
        failures = records.get('__service_failures__', [])
        causal = _service_failure_from_output(completed.stderr, failures, owner_event,
            uncaught_event=getattr(completed, 'execution_evidence', {}).get('uncaught_event'))
        if causal:
            completed.execution_event = merge_execution_events(completed.execution_event, causal)
        elif owner_event.get('state') in {'failed', 'interrupted'}:
            completed.execution_event = merge_execution_events(completed.execution_event, owner_event)
        completed.execution_event = _apply_service_owner_facts(completed.execution_event, owner_event)
        # The process can exit successfully while service close/cleanup fails.
        # Do not publish success, nor attribute that cleanup to model code.
        if completed.returncode == 0 and (owner_event.get('state') in {'failed', 'interrupted'}
                or owner_event.get('owner_cleanup', {}).get('complete') is False):
            completed.returncode = 125
            completed.stderr += '\nNative service did not confirm successful completion and cleanup.'
            with (execution_dir / 'stderr.log').open('a', encoding='utf-8') as stream:
                stream.write('\nNative service did not confirm successful completion and cleanup.')
        return completed
    env = _execution_environment(script=script, input_root=root / 'input',
                                 output_root=root / 'output', sandbox_enabled=True)
    bootstrap = Path(__file__).resolve().parent
    imports = [Path(sysconfig.get_path(name)).resolve()
               for name in ('stdlib', 'platstdlib', 'purelib', 'platlib')]
    imports += [Path(sys.base_prefix) / 'DLLs', bootstrap.parents[2]]
    # Never inherit sys.path wholesale: an editable install may contain a repo.
    env['DF_PROCESSING_SANDBOX_READ_ROOTS'] = json.dumps(
        [str(p) for p in dict.fromkeys([root, bootstrap, *imports])])
    temporary = root / 'work' / '.tmp'
    temporary.mkdir(exist_ok=True)
    env['DF_PROCESSING_SANDBOX_WRITE_ROOTS'] = json.dumps(
        [str(root / 'work'), str(root / 'output')])
    if service_env:
        env.update(service_env)
        mailbox = service_env.get('DF_WORKBOOK_MAILBOX')
        if mailbox:
            for key in ('DF_PROCESSING_SANDBOX_READ_ROOTS','DF_PROCESSING_SANDBOX_WRITE_ROOTS'):
                env[key] = json.dumps([*json.loads(env[key]), str(Path(mailbox).resolve())])
    env['TEMP'] = env['TMP'] = str(temporary)
    uncaught = temporary / ('uncaught-' + uuid.uuid4().hex + '.json')
    env['DF_PROCESSING_UNCAUGHT_EVENT_PATH'] = str(uncaught)
    completed = _run_command([sys.executable, str(script)], cwd=root, env=env,
        timeout_sec=timeout_sec, total_timeout_sec=total_timeout_sec,
        execution_dir=execution_dir)
    evidence = _read_uncaught_event(uncaught)
    completed.execution_evidence = {**getattr(completed, 'execution_evidence', {}),
                                   'uncaught_event': evidence}
    event = _classify_program_failure(dict(getattr(completed, 'execution_event', {})),
                                     completed.stderr, uncaught_event=evidence)
    event['side_effects'] = 'workspace_may_be_partial' if completed.returncode else 'workspace'
    completed.execution_event = event
    return completed


def _run_command(
    command: Sequence[str],
    *,
    cwd: Path,
    env: dict[str, str],
    timeout_sec: int,
    total_timeout_sec: int | float | None = None,
    controlled_wait_state_path: Path | None = None,
    execution_dir: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    started = time.monotonic()
    capture_dir: Path | None = None
    stdout_handle = stderr_handle = None
    capture_error: str | None = None
    if execution_dir is not None:
        try:
            capture_dir = Path(execution_dir).resolve()
            capture_dir.mkdir(parents=True, exist_ok=True)
            stdout_handle = (capture_dir / "stdout.log").open("wb")
            stderr_handle = (capture_dir / "stderr.log").open("wb")
        except OSError as exc:
            capture_error = f"{type(exc).__name__}: {exc}"
            for handle in (stdout_handle, stderr_handle):
                if handle is not None:
                    try:
                        handle.close()
                    except OSError:
                        pass
            capture_dir = None
            stdout_handle = stderr_handle = None
    process_kwargs: dict[str, object] = {
        "cwd": str(cwd),
        "env": env,
        "stdin": subprocess.DEVNULL,
        "stdout": stdout_handle if stdout_handle is not None else subprocess.PIPE,
        "stderr": stderr_handle if stderr_handle is not None else subprocess.PIPE,
        "text": stdout_handle is None,
    }
    if stdout_handle is None:
        process_kwargs.update({"encoding": "utf-8", "errors": "replace"})
    if os.name == "nt":
        process_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
    else:
        process_kwargs["start_new_session"] = True

    def finish(
        completed: subprocess.CompletedProcess[str],
        event: dict[str, object],
        *,
        timeout_message: str = "",
    ) -> subprocess.CompletedProcess[str]:
        """Close capture streams, expose bounded tails, and persist facts."""

        nonlocal stdout_handle, stderr_handle
        for handle in (stdout_handle, stderr_handle):
            if handle is not None:
                try:
                    handle.flush()
                    handle.close()
                except OSError:
                    pass
        stdout_handle = stderr_handle = None
        evidence: dict[str, object] = {
            "capture_complete": capture_dir is not None and capture_error is None,
            "truncated": False,
            "process_terminated": bool(
                process is not None and process.poll() is not None
            ),
        }
        if capture_dir is not None:
            stdout_path = capture_dir / "stdout.log"
            stderr_path = capture_dir / "stderr.log"
            if timeout_message:
                try:
                    with stderr_path.open("ab") as stream:
                        stream.write(("\n" + timeout_message + "\n").encode("utf-8"))
                except OSError as exc:
                    evidence["capture_complete"] = False
                    evidence["capture_error"] = f"{type(exc).__name__}: {exc}"
            stdout_text, stdout_bytes, stdout_truncated = _read_capture_tail(stdout_path)
            stderr_text, stderr_bytes, stderr_truncated = _read_capture_tail(stderr_path)
            if (
                not stdout_path.exists()
                or not stderr_path.exists()
                or stdout_text.startswith("Unable to read captured process output:")
                or stderr_text.startswith("Unable to read captured process output:")
            ):
                evidence["capture_complete"] = False
                evidence.setdefault("capture_error", "captured process stream is missing or unreadable")
            completed.stdout = stdout_text
            completed.stderr = stderr_text
            evidence.update({
                "stdout_file": str(stdout_path),
                "stderr_file": str(stderr_path),
                "stdout_bytes": stdout_bytes,
                "stderr_bytes": stderr_bytes,
                "truncated": stdout_truncated or stderr_truncated,
            })
            event["output_capture"] = {
                key: value
                for key, value in evidence.items()
                if key not in {"stdout_file", "stderr_file", "process_result_file"}
            }
            process_result = {
                "schema_version": "tableflow.processing.process-result.v1",
                "pid": getattr(process, "pid", None),
                "started_monotonic": round(started, 6),
                "ended_monotonic": round(time.monotonic(), 6),
                "returncode": completed.returncode,
                "termination_kind": event.get("termination_kind"),
                "timeout_code": event.get("code") if event.get("state") == "interrupted" else None,
                "stdout_file": str(stdout_path),
                "stderr_file": str(stderr_path),
                "stdout_bytes": stdout_bytes,
                "stderr_bytes": stderr_bytes,
                "capture_complete": evidence["capture_complete"],
                "truncated": evidence["truncated"],
                "execution_event": event,
            }
            try:
                process_result_path = capture_dir / "process_result.json"
                temporary = process_result_path.with_suffix(".tmp")
                temporary.write_text(
                    json.dumps(process_result, ensure_ascii=False, default=str),
                    encoding="utf-8",
                )
                temporary.replace(process_result_path)
                evidence["process_result_file"] = str(process_result_path)
            except OSError as exc:
                evidence["capture_complete"] = False
                evidence["capture_error"] = f"{type(exc).__name__}: {exc}"
        elif capture_error:
            evidence["capture_error"] = capture_error
        cause_evidence = dict(event.get("cause_evidence") or {})
        cause_evidence.setdefault(
            "process_terminated", evidence["process_terminated"]
        )
        event["cause_evidence"] = cause_evidence
        if "output_capture" not in event:
            event["output_capture"] = {
                key: value
                for key, value in evidence.items()
                if key not in {"stdout_file", "stderr_file", "process_result_file"}
            }
        setattr(completed, "execution_evidence", evidence)
        return _with_execution_event(completed, event)

    process = None
    try:
        process = subprocess.Popen(
            list(command),
            **process_kwargs,
        )
        activity_limit = max(1.0, float(timeout_sec))
        configured_total = (
            float(total_timeout_sec)
            if total_timeout_sec is not None
            else float(
                os.getenv(
                    "DF_PROCESSING_SDK_TOTAL_EXEC_TIMEOUT_SEC",
                    str(max(activity_limit * 3.0, activity_limit + 60.0)),
                )
            )
        )
        total_limit = max(
            activity_limit,
            configured_total,
        )
        activity_elapsed = 0.0
        controlled_wait_elapsed = 0.0
        timing_complete = True
        last_sample = time.monotonic()
        timeout_code: str | None = None
        stdout = stderr = ""
        while True:
            try:
                stdout, stderr = process.communicate(timeout=0.2)
                break
            except subprocess.TimeoutExpired:
                now = time.monotonic()
                interval = max(0.0, now - last_sample)
                last_sample = now
                sample_known, wait_active = _workbook_wait_sample(
                    controlled_wait_state_path
                )
                if not sample_known:
                    timing_complete = False
                if wait_active:
                    controlled_wait_elapsed += interval
                else:
                    activity_elapsed += interval
                if timing_complete and activity_elapsed >= activity_limit:
                    timeout_code = "python_activity_timeout"
                    break
                if now - started >= total_limit:
                    timeout_code = "python_total_timeout"
                    break
        if timeout_code is not None:
            _terminate_process_tree(process)
            try:
                stdout, stderr = process.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                stdout, stderr = process.communicate()
            total_elapsed = time.monotonic() - started
            timeout_message = (
                f"Solution subprocess reached its {'activity' if timeout_code == 'python_activity_timeout' else 'total wall-clock'} limit."
            )
            stderr = f"{stderr or ''}\n{timeout_message}".strip()
            completed = subprocess.CompletedProcess(
                args=list(command),
                returncode=124,
                stdout=stdout or "",
                stderr=stderr,
            )
            return finish(
                completed,
                _execution_event(
                    code=timeout_code,
                    state="interrupted",
                    origin=(
                        "model_program"
                        if timeout_code == "python_activity_timeout"
                        and timing_complete
                        and controlled_wait_elapsed <= 0.0
                        else "unknown"
                    ),
                    recovery="wait_operator",
                    elapsed_seconds=total_elapsed,
                    timeout_seconds=timeout_sec,
                    model_actionable=(
                        True
                        if timeout_code == "python_activity_timeout"
                        and timing_complete
                        and controlled_wait_elapsed <= 0.0
                        else None
                    ),
                    safe_to_retry=None,
                    termination_kind=(
                        "resource_limit"
                        if timeout_code == "python_activity_timeout"
                        else "interruption"
                    ),
                    cause_evidence={
                        "deadline_exceeded": True,
                        "activity_elapsed_seconds": round(activity_elapsed, 3),
                        "controlled_wait_seconds": round(controlled_wait_elapsed, 3),
                        "total_elapsed_seconds": round(total_elapsed, 3),
                        "timing_complete": timing_complete,
                    },
                ),
                timeout_message=timeout_message,
            )
        if stdout_handle is not None:
            stdout = stderr = ""
        completed = subprocess.CompletedProcess(
            args=list(command),
            returncode=process.returncode,
            stdout=stdout or "",
            stderr=stderr or "",
        )
        return finish(
            completed,
                _execution_event(
                code="process_exit",
                state="completed" if process.returncode == 0 else "failed",
                # Process creation and return code are facts only.  The owning
                # runner classifies a failed exit from the captured traceback
                # and any correlated service event below.
                origin="none" if process.returncode == 0 else "unknown",
                recovery="none",
                elapsed_seconds=time.monotonic() - started,
                timeout_seconds=timeout_sec,
                model_actionable=False if process.returncode == 0 else None,
                safe_to_retry=None,
                termination_kind="error" if process.returncode else "none",
                cause_evidence={
                    "returncode": int(process.returncode or 0),
                    "entrypoint": "generated_solution_program",
                    "process_started": True,
                },
                ),
        )
    except OSError as exc:
        # Keep the historical return code while adding a machine-readable
        # startup fact.  No command, path, or environment is echoed here.
        completed = subprocess.CompletedProcess(
            args=list(command),
            returncode=127,
            stdout="",
            stderr=f"Failed to start solution subprocess: {type(exc).__name__}: {exc}",
        )
        return finish(
            completed,
            _execution_event(
                code="process_start_failed",
                state="failed",
                origin="harness",
                recovery="wait_operator",
                elapsed_seconds=time.monotonic() - started,
                timeout_seconds=timeout_sec,
                side_effects="none",
                model_actionable=False,
                safe_to_retry=False,
            ),
        )


def _controlled_workbook_wait_active(state_path: Path | None) -> bool:
    """Return true only for a positively observed in-flight native request."""

    return _workbook_wait_sample(state_path)[1]


def _workbook_wait_sample(state_path: Path | None) -> tuple[bool, bool]:
    """Return ``(sample_known, controlled_wait_active)``.

    A pure Python execution has no Workbook state file and its wall time is a
    complete activity measurement.  When a state file is expected, a missing
    or malformed sample makes the split incomplete rather than silently
    charging the uncertain interval to user code.
    """

    if state_path is None:
        return True, False
    try:
        payload = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False, False
    if not isinstance(payload, dict):
        return False, False
    if payload.get("state") != "running":
        return True, False
    if not str(payload.get("active_request_id") or ""):
        return True, False
    return True, str(payload.get("stage") or "") not in {
        "",
        "service_starting",
        "service_ready",
        "completed",
    }
