from __future__ import annotations

import json
import ast
import os
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Sequence

from tableflow.core.execution.bounded import run_bounded_process
from tableflow.core.execution.contracts import ProcessExecutionResult
from tableflow.core.execution.file_io import run_file_io_script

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


# The unified result contract lives in tableflow.core.execution.contracts;
# the processing name is kept as an alias for in-tree consumers.  Positional
# construction (returncode, stdout, stderr, command, output_files) and every
# historical attribute stay source-compatible.
PythonExecutionResult = ProcessExecutionResult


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


def _legacy_file_list_retry_warranted(
    completed: ProcessExecutionResult | subprocess.CompletedProcess[str],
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
    completed: ProcessExecutionResult | subprocess.CompletedProcess[str],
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
        )
    try:
        with prepared_structure_inputs(Path(input_dir).resolve(), plan, timeout_sec=timeout_sec) as prepared:
            result = _run_prepared_solution_script(
                script_path=script, input_dir=prepared, output_dir=output_dir,
                timeout_sec=timeout_sec, sandbox_enabled=sandbox_enabled, structure_prepared=True,
                total_timeout_sec=total_timeout_sec,
                workbook_recalculation_mode=workbook_recalculation_mode,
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
    state_path = (
        Path(service_env["DF_WORKBOOK_STATE_PATH"])
        if service_env and service_env.get("DF_WORKBOOK_STATE_PATH")
        else None
    )
    wait_sampler = (
        (lambda: _workbook_wait_sample(state_path))
        if state_path is not None
        else None
    )
    result = _finalize_process_result(
        run_file_io_script(
            script,
            input_paths=[input_root],
            output_dir=output,
            timeout_sec=timeout_sec,
            env=env,
            cwd=script.parent,
            capture_dir=output.parent / "exec",
            total_timeout_sec=_resolve_total_timeout(timeout_sec, total_timeout_sec),
            wait_sampler=wait_sampler,
        ),
        timeout_sec=timeout_sec,
    )
    uncaught_event = _read_uncaught_event(uncaught_event_path)
    if uncaught_event is not None:
        result.execution_evidence = {
            **(result.execution_evidence or {}),
            "uncaught_event": uncaught_event,
            "uncaught_event_file": str(uncaught_event_path),
        }
    output_files = list(result.output_files)
    execution_events: list[dict[str, object]] = [dict(result.execution_event)]
    input_compatibility_evidence: dict[str, object] | None = None
    if (
        not output_files
        and _legacy_file_list_retry_warranted(result, input_root)
        and (total_timeout_sec is None or time.monotonic() - invocation_started < total_timeout_sec)
    ):
        # A direct ``openpyxl.load_workbook(args.input)`` mistake is safe to
        # bridge only when the workspace has exactly one workbook.  For all
        # other legacy list failures retain the historical file-list retry.
        if _openpyxl_directory_error(result, input_root):
            file_inputs = _single_workbook_inputs(input_root)
            compatibility_kind = "single_workbook_file"
        else:
            file_inputs = sorted(path for path in input_root.iterdir() if path.is_file())
            compatibility_kind = "legacy_file_list"
        if file_inputs:
            legacy_uncaught_path = (
                uncaught_root / f"uncaught-{uuid.uuid4().hex}-legacy.json"
            )
            legacy_result = _finalize_process_result(
                run_file_io_script(
                    script,
                    input_paths=file_inputs,
                    output_dir=output,
                    timeout_sec=timeout_sec,
                    env={
                        **env,
                        "DF_PROCESSING_UNCAUGHT_EVENT_PATH": str(legacy_uncaught_path),
                    },
                    cwd=script.parent,
                    capture_dir=output.parent / "exec-legacy",
                    total_timeout_sec=_resolve_total_timeout(
                        timeout_sec,
                        (
                            total_timeout_sec - (time.monotonic() - invocation_started)
                            if total_timeout_sec is not None
                            else None
                        ),
                    ),
                    wait_sampler=wait_sampler,
                ),
                timeout_sec=timeout_sec,
            )
            legacy_uncaught_event = _read_uncaught_event(legacy_uncaught_path)
            if legacy_uncaught_event is not None:
                legacy_result.execution_evidence = {
                    **(legacy_result.execution_evidence or {}),
                    "uncaught_event": legacy_uncaught_event,
                    "uncaught_event_file": str(legacy_uncaught_path),
                }
            canonical_evidence = dict(result.execution_evidence or {})
            legacy_evidence = dict(legacy_result.execution_evidence or {})
            legacy_evidence["input_compatibility"] = {
                "kind": compatibility_kind,
                "canonical_input_kind": "directory",
                "selected_workbook": file_inputs[0].name
                if compatibility_kind == "single_workbook_file"
                else None,
                "contract_preserved": True,
            }
            input_compatibility_evidence = dict(legacy_evidence["input_compatibility"])
            legacy_result.execution_evidence = legacy_evidence
            execution_events.append(dict(legacy_result.execution_event))
            legacy_output_files = list(legacy_result.output_files)
            if legacy_result.returncode == 0 or legacy_output_files:
                result = legacy_result
                output_files = legacy_output_files
            else:
                # Preserve the canonical directory ABI as the primary command,
                # but do not hide a real workbook-processing failure reached by
                # the supported file-list compatibility path.  Both traces are
                # factual execution feedback and their labels prevent the model
                # from mistaking the compatibility failure for the canonical
                # invocation contract.
                result = ProcessExecutionResult(
                    returncode=result.returncode,
                    stdout=(
                        f"[canonical_directory_input]\n{result.stdout}\n"
                        "[file_list_compatibility]\n"
                        f"{legacy_result.stdout}"
                    ).strip(),
                    stderr=(
                        f"[canonical_directory_input]\n{result.stderr}\n"
                        "[file_list_compatibility]\n"
                        f"{legacy_result.stderr}"
                    ).strip(),
                    command=result.command,
                    output_files=output_files,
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
                result.execution_event = combined_event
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
                result.execution_evidence = combined_evidence
    execution_event = dict(result.execution_event)
    execution_event.setdefault("schema_version", EVENT_SCHEMA)
    execution_event.setdefault("stage", "python")
    execution_event = _classify_program_failure(
        execution_event,
        result.stderr,
        uncaught_event=(result.execution_evidence or {}).get("uncaught_event"),
    )
    execution_event["artifact_available"] = bool(output_files)
    if result.returncode == 0 and output_files:
        execution_event["side_effects"] = "durable_candidate"
        execution_event["effects"] = {
            "request": "durable_candidate",
            "session": "durable_candidate",
            "script": "durable_candidate",
        }
    elif result.returncode != 0 and output_files:
        execution_event["side_effects"] = "private_partial"
        execution_event["effects"] = {
            "request": "private_partial",
            "session": "unknown",
            "script": "started_unknown",
        }
    elif result.returncode != 0:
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
    execution_evidence = dict(result.execution_evidence or {})
    if len(execution_events) > 1:
        execution_evidence.setdefault("attempts", execution_events)
    if input_compatibility_evidence is not None:
        execution_evidence["input_compatibility"] = input_compatibility_evidence
    return PythonExecutionResult(
        returncode=result.returncode,
        stdout=result.stdout[-20000:],
        stderr=result.stderr[-20000:],
        command=result.command,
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
    # boundary. Benchmark/service run roots can already be deep, so keep this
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


def _resolve_total_timeout(
    timeout_sec: int | float,
    total_timeout_sec: int | float | None,
) -> float:
    """Resolve the wall-clock cap: explicit value, else the SDK env default."""

    if total_timeout_sec is not None:
        return max(0.0, float(total_timeout_sec))
    activity_limit = max(1.0, float(timeout_sec))
    return float(
        os.getenv(
            "DF_PROCESSING_SDK_TOTAL_EXEC_TIMEOUT_SEC",
            str(max(activity_limit * 3.0, activity_limit + 60.0)),
        )
    )


def _event_from_process_result(
    result: ProcessExecutionResult,
    *,
    timeout_sec: int,
) -> dict[str, object]:
    """Map core engine facts onto the processing execution-event schema."""

    evidence = result.evidence or {}
    if result.timed_out:
        kind = "activity" if evidence.get("timeout_kind") == "activity" else "total"
        activity_owned = (
            kind == "activity"
            and evidence.get("timing_complete") is True
            and float(evidence.get("controlled_wait_seconds") or 0.0) <= 0.0
        )
        return _execution_event(
            code="python_activity_timeout" if kind == "activity" else "python_total_timeout",
            state="interrupted",
            origin="model_program" if activity_owned else "unknown",
            recovery="wait_operator",
            elapsed_seconds=evidence.get("elapsed_seconds", 0.0),
            timeout_seconds=timeout_sec,
            model_actionable=True if activity_owned else None,
            safe_to_retry=None,
            termination_kind="resource_limit" if kind == "activity" else "interruption",
            cause_evidence={
                "deadline_exceeded": True,
                "activity_elapsed_seconds": evidence.get("activity_elapsed_seconds", 0.0),
                "controlled_wait_seconds": evidence.get("controlled_wait_seconds", 0.0),
                "total_elapsed_seconds": round(float(evidence.get("elapsed_seconds") or 0.0), 3),
                "timing_complete": evidence.get("timing_complete", True),
            },
        )
    if result.returncode == 127 and evidence.get("process_started") is False:
        return _execution_event(
            code="process_start_failed",
            state="failed",
            origin="harness",
            recovery="wait_operator",
            elapsed_seconds=evidence.get("elapsed_seconds", 0.0),
            timeout_seconds=timeout_sec,
            side_effects="none",
            model_actionable=False,
            safe_to_retry=False,
        )
    return _execution_event(
        code="process_exit",
        state="completed" if result.returncode == 0 else "failed",
        # Process creation and return code are facts only.  The owning
        # runner classifies a failed exit from the captured traceback
        # and any correlated service event below.
        origin="none" if result.returncode == 0 else "unknown",
        recovery="none",
        elapsed_seconds=evidence.get("elapsed_seconds", 0.0),
        timeout_seconds=timeout_sec,
        model_actionable=False if result.returncode == 0 else None,
        safe_to_retry=None,
        termination_kind="error" if result.returncode else "none",
        cause_evidence={
            "returncode": int(result.returncode or 0),
            "entrypoint": "generated_solution_program",
            "process_started": True,
        },
    )


def _finalize_process_result(
    result: ProcessExecutionResult,
    *,
    timeout_sec: int,
) -> ProcessExecutionResult:
    """Fold core engine facts into the processing execution records.

    The process lifecycle runs in ``tableflow.core.execution``; this layer
    keeps the processing-private records: the execution event, the bounded
    evidence dict (capture facts, no engine timings) and the durable
    ``process_result.json`` audit file.
    """

    event = _event_from_process_result(result, timeout_sec=timeout_sec)
    core = result.evidence or {}
    evidence: dict[str, object] = {
        "capture_complete": bool(core.get("capture_complete", False)),
        "truncated": bool(core.get("truncated", False)),
        "process_terminated": bool(core.get("process_terminated")),
    }
    if "capture_error" in core:
        evidence["capture_error"] = core["capture_error"]
    if "stdout_file" in core:
        evidence.update({
            "stdout_file": core["stdout_file"],
            "stderr_file": core["stderr_file"],
            "stdout_bytes": core["stdout_bytes"],
            "stderr_bytes": core["stderr_bytes"],
        })
        process_result = {
            "schema_version": "tableflow.processing.process-result.v1",
            "pid": core.get("pid"),
            "started_monotonic": core.get("started_monotonic"),
            "ended_monotonic": core.get("ended_monotonic"),
            "returncode": result.returncode,
            "termination_kind": event.get("termination_kind"),
            "timeout_code": event.get("code") if event.get("state") == "interrupted" else None,
            "stdout_file": evidence["stdout_file"],
            "stderr_file": evidence["stderr_file"],
            "stdout_bytes": evidence["stdout_bytes"],
            "stderr_bytes": evidence["stderr_bytes"],
            "capture_complete": evidence["capture_complete"],
            "truncated": evidence["truncated"],
            "execution_event": event,
        }
        try:
            process_result_path = Path(str(core["stdout_file"])).parent / "process_result.json"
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
    event["output_capture"] = {
        key: value
        for key, value in evidence.items()
        if key not in {"stdout_file", "stderr_file", "process_result_file"}
    }
    cause_evidence = dict(event.get("cause_evidence") or {})
    cause_evidence.setdefault("process_terminated", evidence["process_terminated"])
    event["cause_evidence"] = cause_evidence
    result.execution_event = event
    result.execution_evidence = evidence
    return result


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
    # The bounded process engine lives in tableflow.core.execution; this
    # wrapper keeps the historical CompletedProcess contract, including the
    # execution_event / execution_evidence attributes, for in-tree callers.
    result = _finalize_process_result(
        run_bounded_process(
            command,
            timeout_sec=timeout_sec,
            total_timeout_sec=_resolve_total_timeout(timeout_sec, total_timeout_sec),
            env=env,
            cwd=cwd,
            capture_dir=execution_dir,
            wait_sampler=(
                (lambda: _workbook_wait_sample(controlled_wait_state_path))
                if controlled_wait_state_path is not None
                else None
            ),
        ),
        timeout_sec=timeout_sec,
    )
    completed = subprocess.CompletedProcess(
        args=list(result.command),
        returncode=result.returncode,
        stdout=result.stdout,
        stderr=result.stderr,
    )
    setattr(completed, "execution_evidence", dict(result.execution_evidence))
    return _with_execution_event(completed, result.execution_event)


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
