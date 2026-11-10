"""Private JSON-only workbook service. No generated code executes in this process."""
from contextlib import contextmanager
import json
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any
from zipfile import BadZipFile, ZipFile
from xml.etree import ElementTree



_SERVICE_STATE_SCHEMA = "tableflow.processing.workbook-service-state.v2"


class WorkbookServiceStartupError(RuntimeError):
    """Raised before generated code starts when the IPC worker is unavailable."""

    def __init__(self, event: dict[str, Any]):
        super().__init__(str(event.get("code") or "workbook_service_start_failed"))
        self.execution_event = event


class WorkbookTransactionInvalid(RuntimeError):
    """A prior failure owns the cause; a later close must not replace it."""

    def __init__(self, cause):
        super().__init__('A failed operation invalidated this transaction; discard it')
        self.cause = dict(cause or {})


_NATIVE_MUTATION_METHODS = frozenset({
    "write", "format", "edit_axis", "copy_range", "filter", "pivot",
    "chart", "update_chart", "add_sheet", "delete_sheet", "rename_sheet",
    "objects", "object", "add_table", "update_table",
})


def _native_exception_summary(exc: BaseException) -> dict[str, Any]:
    """Keep bounded HRESULT/EXCEPINFO facts at the service boundary.

    The service is the last process that sees the native exception.  It must
    preserve the request identity and native codes for the parent runner, but
    it must not expose a traceback, private path, or a guessed business cause.
    """

    def _code(value: Any) -> dict[str, Any] | None:
        if not isinstance(value, int):
            return None
        unsigned = value & 0xFFFFFFFF
        return {"signed": int(value), "unsigned": unsigned,
                "hex": f"0x{unsigned:08X}"}

    result: dict[str, Any] = {"exception_type": type(exc).__name__}
    hresult = _code(getattr(exc, "hresult", None))
    if (hresult is None and getattr(exc, "args", None)
            and type(exc).__name__.casefold() in {"com_error", "comerror"}):
        hresult = _code(exc.args[0])
    if isinstance(exc, OSError):
        result["errno"] = exc.errno
        result["winerror"] = getattr(exc, "winerror", None)
    if hresult is not None:
        result["hresult"] = hresult
    excepinfo = getattr(exc, "excepinfo", None)
    if isinstance(excepinfo, tuple):
        summary: dict[str, Any] = {"length": len(excepinfo)}
        if len(excepinfo) > 1 and excepinfo[1] is not None:
            summary["source"] = str(excepinfo[1])[:160]
        if len(excepinfo) > 2 and excepinfo[2] is not None:
            summary["description"] = str(excepinfo[2])[:320]
        if len(excepinfo) > 5:
            scode = _code(excepinfo[5])
            if scode is not None:
                summary["scode"] = scode
                result["scode"] = scode
        result["excepinfo"] = summary
    result["message"] = str(exc)[:400]
    result["is_com_shaped"] = bool(
        hresult is not None or isinstance(excepinfo, tuple)
        or type(exc).__name__.casefold() in {"com_error", "comerror"}
    )
    transport_codes = {
        0x80010001, 0x80010007, 0x80010012, 0x80010100,
        0x80010108, 0x8001010A, 0x800706BA, 0x80080005,
    }
    observed_codes = {
        item.get("unsigned")
        for item in (hresult, result.get("scode"))
        if isinstance(item, dict)
    }
    result["resource_failure"] = bool(observed_codes & {0x8007000E, 0x80070008, 0x80070070})
    text = str(exc).casefold()
    result["transport"] = bool(
        observed_codes & transport_codes
        or "rpc" in text
        or "server disconnected" in text
        or "server unavailable" in text
        or "call was rejected by callee" in text
    )
    return result


def _write_service_state(path: Path, *, stage: str, state: str = "running", **facts: Any) -> None:
    """Atomically publish private lifecycle facts for the owning runner.

    This file is runtime evidence, never model context.  Atomic replacement
    prevents a killed Excel worker from leaving a half-written JSON record.
    """

    previous: dict[str, Any] = {}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
        previous = loaded if isinstance(loaded, dict) else {}
    except (OSError, json.JSONDecodeError):
        pass
    raw_request_effect = str(facts.get("side_effects") or "unknown")
    request_effect = {
        "private_open_workbook": "none",
        "private_modified_workbook": "partial",
        "private_saved_workbook": "durable_candidate",
    }.get(raw_request_effect, raw_request_effect)
    old_session = str((previous.get("effects") or {}).get("session") or "none")
    rank = {"none": 0, "not_started": 0, "durable_candidate": 1, "partial": 2, "unknown": 3}
    if request_effect == "durable_candidate":
        # Successful atomic publication resolves provisional private mutation
        # uncertainty for this transaction.  A committed candidate must not
        # remain labelled unknown merely because it was open before saving.
        session_effect = "durable_candidate"
    else:
        session_effect = (
            request_effect
            if rank.get(request_effect, 3) > rank.get(old_session, 0)
            else old_session
        )
    payload = {
        "schema_version": _SERVICE_STATE_SCHEMA,
        "stage": str(stage),
        "state": str(state),
        "updated_monotonic": round(time.monotonic(), 6),
        **facts,
    }
    payload["effects"] = {
        "request": request_effect,
        "session": session_effect,
        "script": "durable_candidate" if session_effect == "durable_candidate" else (
            "started_unknown" if session_effect in {"partial", "unknown"} else "not_started"
        ),
    }
    temporary = path.with_name(
        f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    )
    temporary.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    # Windows can briefly deny ``ReplaceFile`` while the owning runner is
    # polling this evidence file (or while an endpoint scanner has it open).
    # A transient reader must not abort an otherwise valid workbook request.
    # Keep the publication atomic and bounded: retry the same private payload
    # for at most one second, then surface a genuine persistent I/O failure.
    deadline = time.monotonic() + 1.0
    while True:
        try:
            temporary.replace(path)
            break
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.02)


def _read_service_state(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}

def _operation_focus_ranges(events):
    """Return bounded native-operation ranges for candidate formula evidence."""

    ranges = []
    for event in events or []:
        if not isinstance(event, dict):
            continue
        sheet = event.get('sheet')
        address = event.get('range') or event.get('destination')
        if isinstance(sheet, str) and sheet and isinstance(address, str) and address:
            candidate = f"{sheet}!{address}"
            if candidate not in ranges:
                ranges.append(candidate)
    return ranges[:200]


def _retain_failure_during_rollback(path, previous, method, params, response):
    """Discarding a failed transaction is cleanup, not a new root cause.

    Only the immediately preceding failed request is retained. A successful
    subsequent open/read/write clears it normally; caught validation errors
    must not poison an otherwise recovered script forever.
    """
    if (previous.get('state') != 'failed' or method != 'close'
            or params != {'commit': False}):
        return
    facts = {k: v for k, v in previous.items()
             if k not in {'schema_version', 'updated_monotonic', 'effects', 'stage', 'state'}}
    facts['cleanup'] = {
        'request_id': response.get('request_id'), 'ok': response.get('ok'),
        'error_details': response.get('error_details'),
    }
    _write_service_state(path, stage=previous['stage'], state='failed', **facts)


def _begin_request_boundary(api: Any) -> None:
    """Isolate this IPC request from the previous operation's mutation state.

    ``WorkbookOperations`` owns per-request mutation evidence, while the
    service owns session-wide revision, receipts, and poison state. A new
    request must clear only the former *before* its envelope or parameters are
    inspected: a typo after a completed write is not a partial second write.
    Existing poison is deliberately held outside this helper and is never
    cleared here.
    """

    if api is not None:
        api.begin_operation("<request-validation>")


def _service_error_details(
    exc: BaseException,
    *,
    method: str,
    request_id: str,
    api: Any = None,
    poisoned: bool = False,
    parameter_names: list[str] | None = None,
    lifecycle_started: bool = False,
    request_stage: str = "",
) -> tuple[dict[str, Any], bool]:
    """Classify a request without treating every Python exception as a write.

    ``WorkbookOperations`` marks the exact point at which a COM mutation is
    attempted.  Validation failures before that point leave the transaction
    usable; a mutation or an unknown COM state remains conservatively poisoned.
    The second tuple member is the new poison state.
    """

    operation_phase = str(getattr(api, "operation_phase", "") or "")
    mutation_started = bool(getattr(api, "mutation_started", False))
    native = _native_exception_summary(exc)
    native_is_transport = bool(native.get("transport"))
    native_is_actionable = bool(
        native.get("is_com_shaped")
        and not native_is_transport
        and not native.get("resource_failure")
        and method in _NATIVE_MUTATION_METHODS
        and (mutation_started or operation_phase == "mutation")
    )
    if method == "open" and request_stage == "admission_wait" and isinstance(exc, PermissionError):
        return {
            "code": "excel_lock_access_denied", "message": str(exc),
            "operation": method, "phase": "admission_wait", "request_id": request_id,
            "side_effects": "none", "origin": "harness", "model_actionable": False,
            "details": {"request_stage": request_stage, "workbook_open_started": False,
                        "required_action": "repair_host_lock_permissions_before_resuming"},
        }, poisoned
    if method == "open" and request_stage == "admission_wait" and isinstance(exc, TimeoutError):
        # The executor has not acquired Excel or opened this workbook. This is
        # measured scheduler contention, not generated-code failure. Reporting
        # no request-side mutation also prevents a spurious close masking it.
        return {
            "code": "excel_admission_timeout", "message": str(exc),
            "operation": method, "phase": "admission_wait", "request_id": request_id,
            "side_effects": "none", "origin": "external_infrastructure", "model_actionable": False,
            "details": {"request_stage": request_stage, "workbook_open_started": False},
        }, poisoned
    if isinstance(exc, WorkbookTransactionInvalid):
        details = dict(exc.cause)
        details.setdefault("code", "transaction_invalid")
        details.setdefault("origin", "unknown")
        details.setdefault("model_actionable", None)
        details["request_id"] = request_id
        details["side_effects"] = "partial"
        details["details"] = {**(details.get("details") or {}), "blocked_operation": method}
        return details, True
    if exc.__class__.__name__ == "WorkbookProtocolError" and hasattr(exc, "to_dict"):
        details = exc.to_dict()
        # Shared validators populate these keys with empty defaults, so
        # setdefault cannot bind their errors to the active request. Request
        # identity and revision come from the worker, not the nested error.
        details["operation"] = details.get("operation") or method
        details["request_id"] = request_id
        details["workbook_revision"] = getattr(api, "workbook_revision", None)
        nested = details.setdefault("details", {})
        if isinstance(nested, dict):
            nested.setdefault("parameter_names", list(parameter_names or []))
            if native.get("is_com_shaped"):
                nested.setdefault("native_exception", native)
        # A native rejection may arrive wrapped in WorkbookProtocolError
        # (the operation layer adds address/formula evidence).  Promote that
        # bounded native summary into the causal evidence channel as well so
        # the service-failure event, the client marker and the parent runner
        # carry the same HRESULT/EXCEPINFO facts.  This is provenance only;
        # it does not infer a business error or grant retry permission.
        nested_native = nested.get("native_exception") if isinstance(nested, dict) else None
        if isinstance(nested_native, dict):
            details.setdefault(
                "cause_evidence",
                {
                    "native_exception": dict(nested_native),
                    "native_exception_transport": bool(
                        nested_native.get("transport")
                    ),
                    "classification_basis": (
                        "deterministic_native_mutation_rejection"
                        if details.get("model_actionable") is True
                        else "native_exception_preserved_without_semantic_attribution"
                    ),
                },
            )
        # A protocol-shaped exception can still be raised after COM has
        # started a mutation (for example while normalizing a late object
        # property).  Never let its ValueError ancestry downgrade an
        # uncertain transaction to a harmless validation error.
        declared_side_effects = str(details.get("side_effects") or "unknown")
        if mutation_started and declared_side_effects == "none":
            details["phase"] = "mutation"
            details["side_effects"] = "partial"
            poisoned = True
        elif lifecycle_started and method in {"open", "close"} and declared_side_effects == "none":
            details["phase"] = "lifecycle"
            details["side_effects"] = "unknown"
            poisoned = True
        details.setdefault("origin", "model_program")
        details.setdefault("model_actionable", True)
        # The worker already has exact actionable protocol facts (including
        # sheet names and argument locations). Preserve them in the causal
        # channel; a later close/cleanup error must not erase that evidence.
        details["cause_evidence"] = {
            **dict(details.get("cause_evidence") or {}),
            "protocol_error": {key: value for key, value in details.items()
                               if key != "cause_evidence"},
        }
        return details, poisoned or details.get("side_effects") != "none"

    if method in {"open", "close"}:
        phase = "lifecycle" if lifecycle_started else "validation"
    elif mutation_started:
        phase = "mutation"
    elif method in {"read", "read_facts", "sheets", "objects", "chart_info", "format_info", "observe"}:
        # Reads can cross the Excel calculation barrier or leave COM in an
        # unknown state.  Without a positive completion proof we do not allow
        # a later commit to claim that the workbook is still clean.
        phase = "read"
    elif operation_phase == "validation":
        phase = "validation"
    else:
        phase = "execution"

    side_effects = "none" if phase == "validation" else (
        "partial" if mutation_started else "unknown"
    )
    new_poisoned = poisoned or side_effects != "none"
    details = {
        "code": "workbook_operation_failed",
        "message": str(exc),
        "operation": method,
        "phase": phase,
        "side_effects": side_effects,
        "request_id": request_id,
        "workbook_revision": getattr(api, "workbook_revision", None),
        "origin": "harness" if phase == "validation" else "unknown",
        "model_actionable": False if phase == "validation" else None,
        "details": {
            "parameter_names": list(parameter_names or []),
            "operation_phase": operation_phase or "unknown",
        },
    }
    if native.get("is_com_shaped"):
        details["details"]["native_exception"] = native
        details["cause_evidence"] = {
            "native_exception": native,
            "native_exception_transport": native_is_transport,
            "classification_basis": (
                "deterministic_native_mutation_rejection"
                if native_is_actionable
                else "native_exception_preserved_without_semantic_attribution"
            ),
        }
    if native_is_actionable:
        # A non-transport Excel rejection at a mutation boundary is a
        # deterministic operation/parameter fact (for example an invalid
        # Formula assignment).  It is safe to feed back to the generated
        # program, but it does not grant a retry; cleanup ownership remains a
        # separate decision.
        details["origin"] = "model_program"
        details["model_actionable"] = True
        details["recovery_action"] = "none"
    elif native_is_transport:
        details["origin"] = "external_infrastructure"
        details["model_actionable"] = False
    return details, new_poisoned


def _path_protocol_error(message):
    # The service also starts as a standalone script. Import after its
    # namespace bootstrap, not through a top-level relative import.
    from tableflow.processing.runtime.workbook_contract import WorkbookProtocolError
    return WorkbookProtocolError('invalid_workbook_path', message)


def safe_name(root, name):
    """Resolve basenames or absolute CLI paths inside the same authorized root."""
    try:
        name = os.fspath(name)
    except TypeError as exc:
        raise _path_protocol_error('Workbook path must be a string or PathLike value') from exc
    if not isinstance(name, str):
        raise _path_protocol_error('Workbook path must be text')
    requested = Path(name)
    if (not name or '\x00' in name or '..' in requested.parts or ':' in requested.name
            or requested.suffix.lower() not in {'.xlsx', '.xlsm'}
            or (not requested.is_absolute() and not requested.parts)):
        raise _path_protocol_error('Use an XLSX/XLSM basename or an absolute path in the authorized directory')
    root = root.resolve()
    # Make relative paths absolute before checking every parent component.  A
    # relative ``subdir/link/output.xlsx`` otherwise compares its parents to
    # the caller's cwd and can skip an in-root link component entirely.
    path = requested if requested.is_absolute() else root / requested
    try:
        resolved = path.resolve()
    except RuntimeError as exc:
        raise _path_protocol_error('Workbook path cannot be resolved safely') from exc
    try:
        resolved.relative_to(root)
    except ValueError as exc:
        raise _path_protocol_error('Workbook path is outside the authorized directory or is a link') from exc
    current = path
    while current != root and current != current.parent:
        is_junction = getattr(current, 'is_junction', None)
        if current.is_symlink() or (callable(is_junction) and is_junction()):
            raise _path_protocol_error('Workbook path is outside the authorized directory or is a link')
        current = current.parent
    if path.is_symlink():
        raise _path_protocol_error('Workbook path is outside the authorized directory or is a link')
    return resolved


def safe_source_name(inputs, outputs, name, *, scratch_root=None):
    """Read an input or this execution's scratch draft, never another task.

    Basenames still resolve only against inputs. A scratch source must be an
    explicit absolute path; no file-order or basename fallback is introduced.
    Validate against the owning execution root so links at .t/scratch itself
    are checked too, not just links below that directory. Outputs and all other
    private/runtime directories remain forbidden as sources.
    """
    try:
        text = os.fspath(name)
    except TypeError:
        return safe_name(inputs, name)
    if not isinstance(text, str):
        return safe_name(inputs, name)
    requested = Path(text)
    scratch_root = Path(scratch_root) if scratch_root is not None else outputs.parent / '.t' / 'scratch'
    if requested.is_absolute():
        try:
            requested.relative_to(scratch_root)
        except ValueError:
            pass
        else:
            # The executor supplies its exact script-owned scratch root;
            # service requests cannot select or widen it. Checking from that
            # script directory also detects links at .t or scratch itself.
            return safe_name(scratch_root.parent.parent, requested)
    return safe_name(inputs, name)


def safe_destination_name(outputs, name, *, scratch_root=None):
    """Save a published output or an explicit execution-owned scratch draft.

    Reuse the same exact-root/link/traversal validator as source admission.
    Only outputs are eligible final artifacts; scratch remains intermediate.
    """
    return safe_source_name(outputs, outputs, name, scratch_root=scratch_root)


def _normalize_private_sheet_selection(book, retry_call):
    """Ungroup saved sheet selections on the service's private workbook only.

    OOXML producers may preserve tabSelected on the old sheet while adding a
    selected new sheet. Excel opens that as group-edit mode, where PivotTable
    creation is forbidden. Selection is UI state, not an operation requested
    from the model; do not change data or ask it to reconstruct its draft.
    """
    windows = retry_call(lambda: book.Windows, stage='selection_windows')
    count = int(retry_call(lambda: windows.Count, stage='selection_window_count'))
    for index in range(1, count + 1):
        window = retry_call(lambda index=index: windows.Item(index), stage='selection_window')
        selected = int(retry_call(lambda: window.SelectedSheets.Count, stage='selection_group_count'))
        if selected <= 1:
            continue
        retry_call(lambda: window.Activate(), stage='selection_activate_private_window')
        retry_call(lambda: book.ActiveSheet.Select(Replace=True), stage='selection_ungroup')
        remaining = int(retry_call(lambda: window.SelectedSheets.Count, stage='selection_group_verify'))
        if remaining != 1:
            raise RuntimeError('Private Excel workbook remains in grouped-sheet edit mode')


def _read_calculation_barrier(
    app,
    book,
    staged,
    mode,
    timeout,
    revision,
    last_revision,
    calculate_fn,
    retry_call,
):
    """Refresh an in-memory workbook exactly once for each dirty revision.

    This is a read consistency barrier, not a submission check.  It does not
    save or publish anything and it never runs when the legacy ``off`` mode is
    selected.  Callers keep the returned revision only after the calculation
    reaches Excel's completion state; an exception therefore cannot expose a
    stale dependent value as a successful read.
    """

    normalized_mode = str(mode or "off").strip().casefold()
    if normalized_mode == "off" or int(revision) <= int(last_revision):
        return int(last_revision), None
    method = "full_rebuild" if normalized_mode == "required" else "automatic"
    report = calculate_fn(
        app,
        book,
        staged,
        calculation_method=method,
        timeout_sec=max(1, int(timeout)),
        retry_call=retry_call,
    )
    return int(revision), report


@contextmanager
def workbook_service(input_root, output_root, timeout, *, excel_recalculation_mode="off", scratch_root=None, task_excel_host=None):
    from .excel_recalculation import _read_owned_pid_file, _confirm_owned_cleanup, _quarantine_owned_excel
    # The handle is supplied only by the trusted task owner, never by an IPC
    # request or a generated program. Old standalone calls stay isolated.
    try:
        host_directory = task_excel_host.ensure(timeout) if task_excel_host is not None else None
    except Exception as exc:
        raise WorkbookServiceStartupError({
            'schema_version':'tableflow.processing.execution-event.v2',
            'stage':'service_starting','code':'task_excel_host_startup_failed',
            'state':'failed','origin':'external_infrastructure','model_actionable':False,
            'termination_kind':'interruption', 'effects':{'request':'none','session':'none','script':'not_started'},
            'cause_evidence':{'message':str(exc),'error_type':type(exc).__name__},
            'recovery_action':'wait_operator','safe_to_retry':None,
        }) from exc
    mailbox_parent = output_root.parent / '.t'
    mailbox_parent.mkdir(parents=True, exist_ok=True)
    mailbox = Path(tempfile.mkdtemp(prefix='wb-', dir=mailbox_parent))
    with tempfile.TemporaryDirectory(prefix='tf-wb-', ignore_cleanup_errors=True) as private:
        private = Path(private)
        # Keep the state beside the private IPC mailbox so the generated-code
        # client can report bounded lifecycle facts without access to the
        # service's private workbook directory.
        state_path = mailbox / "service-state.json"
        # The service has not accepted a request and generated code has not
        # started at this boundary.  Recording ``unknown`` here would poison
        # the whole session before any operation had a chance to run.
        _write_service_state(
            state_path,
            stage="service_starting",
            side_effects="none",
        )
        command = [sys.executable, str(Path(__file__).resolve()), str(mailbox),
                   str(input_root), str(output_root), str(private), str(timeout),
                   str(excel_recalculation_mode or "off"), str(state_path),
                   str(scratch_root or output_root.parent / '.t' / 'scratch')]
        if host_directory is not None:
            command.append(str(host_directory))
        log = (output_root.parent / 'workbook-service.log').open('w', encoding='utf-8')
        process_kwargs = {
            "stdout": log,
            "stderr": log,
            "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0),
        }
        if os.name != "nt":
            process_kwargs["start_new_session"] = True
        process = subprocess.Popen(command, **process_kwargs)
        watchdog_stop = threading.Event()
        watchdog_fired = threading.Event()

        def stop_stuck_service() -> None:
            """Enforce a per-request deadline, never a service-lifetime limit."""

            active_since: float | None = None
            active_identity: tuple[str, str, str] | None = None
            prior: dict[str, Any] = {}
            while not watchdog_stop.wait(0.1):
                prior = _read_service_state(state_path)
                stage = str(prior.get("stage") or "unknown")
                state = str(prior.get("state") or "running")
                identity = (
                    str(prior.get("active_request_id") or ""),
                    str(prior.get("active_method") or ""),
                    str(prior.get("updated_monotonic") or ""),
                )
                request_active = bool(
                    state == "running"
                    and identity[0]
                    and stage
                    not in {"service_starting", "service_ready", "completed"}
                )
                if not request_active:
                    active_since = None
                    active_identity = None
                    continue
                # Every lifecycle publication is positive progress.  Reset the
                # inactivity clock even when a long close request moves from
                # candidate calculation to baseline calculation under the
                # same request id.
                if identity != active_identity:
                    active_identity = identity
                    active_since = time.monotonic()
                    continue
                if active_since is None or time.monotonic() - active_since <= max(
                    1.0, float(timeout) + 5.0
                ):
                    continue
                break
            else:
                return
            if watchdog_stop.is_set():
                return
            watchdog_fired.set()
            side_effects = str(prior.get("side_effects") or "unknown")
            _write_service_state(
                state_path,
                stage=str(prior.get("stage") or "unknown"),
                state="interrupted",
                code="workbook_service_timeout",
                origin="unknown",
                side_effects=side_effects,
                recovery_action=("retry_admission" if str(prior.get("stage")) == "admission_wait" and side_effects == "none" else "wait_operator"),
                termination_kind="interruption",
                model_actionable=None,
                cause_evidence={
                    "watchdog_deadline_exceeded": True,
                    "last_completed_request_id": prior.get("last_completed_request_id"),
                    "active_request_id": prior.get("active_request_id"),
                    "active_method": prior.get("active_method"),
                },
            )
            try:
                (mailbox / "stop").touch(exist_ok=True)
            except OSError:
                pass
            _quarantine_owned_excel(_read_owned_pid_file(private / 'owned.json'))
            _terminate_workbook_service_process(process)

        watchdog = threading.Thread(
            target=stop_stuck_service,
            name="tableflow-workbook-service-watchdog",
            daemon=True,
        )
        watchdog.start()
        records = {}
        startup_error_event: dict[str, Any] | None = None
        try:
            # The child is ready to receive IPC before generated code starts.
            # Excel admission itself remains explicit at the first ``open``.
            # Importing the complete SDK can exceed 10s on Windows before COM
            # receives any request. Bound admission by the caller's existing
            # operation budget, with a 30s ceiling; never invent a new budget.
            ready_deadline = time.monotonic() + min(30.0, max(1.0, float(timeout)))
            while time.monotonic() < ready_deadline:
                state = _read_service_state(state_path)
                if state.get("stage") == "service_ready":
                    break
                if process.poll() is not None:
                    break
                time.sleep(0.02)
            else:
                state = _read_service_state(state_path)
            if state.get("stage") != "service_ready":
                _quarantine_owned_excel(_read_owned_pid_file(private / 'owned.json'))
                _terminate_workbook_service_process(process)
                # The worker's exit is only a process fact.  The final retry
                # decision is filled in by the owner-cleanup block below,
                # after the service process and its resources are accounted
                # for.  Do not leak a provisional ``safe_to_retry`` value.
                startup_error_event = {
                    "schema_version": "tableflow.processing.execution-event.v2",
                    "stage": "service_starting",
                    "code": "workbook_service_not_ready",
                    "state": "failed",
                    "origin": "external_infrastructure" if process.poll() is not None else "unknown",
                    "model_actionable": False if process.poll() is not None else None,
                    "termination_kind": "interruption",
                    "cause_evidence": {
                        "worker_exit_code": process.poll(),
                        "ready_deadline_exceeded": process.poll() is None,
                    },
                    "effects": {"request": "none", "session": "none", "script": "not_started"},
                    "recovery_action": "retry_admission" if process.poll() is not None else "wait_operator",
                    "safe_to_retry": None,
                }
                raise WorkbookServiceStartupError(startup_error_event)
            yield {
                'DF_WORKBOOK_MAILBOX': str(mailbox),
                'DF_WORKBOOK_TIMEOUT': str(timeout),
                'DF_WORKBOOK_STATE_PATH': str(state_path),
            }, records
        finally:
            watchdog_stop.set()
            (mailbox / 'stop').touch()
            try: process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                _quarantine_owned_excel(_read_owned_pid_file(private / 'owned.json'))
                _terminate_workbook_service_process(process)
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
            watchdog.join(timeout=1)
            owned_cleanup = _confirm_owned_cleanup(_read_owned_pid_file(private / 'owned.json'))
            if host_directory is not None:
                child_state = _read_service_state(state_path)
                if watchdog_fired.is_set() or child_state.get('owner_cleanup', {}).get('complete') is not True:
                    from .excel_recalculation import _invalidate_task_excel
                    owned_cleanup = _invalidate_task_excel(host_directory)
            log.close()
            report = private / 'records.json'
            if report.exists(): records.update(json.loads(report.read_text(encoding='utf-8')))
            failure_report = private / 'service-failures.json'
            if failure_report.exists():
                try:
                    failures = json.loads(failure_report.read_text(encoding='utf-8'))
                except (OSError, json.JSONDecodeError):
                    failures = []
                if isinstance(failures, list):
                    records["__service_failures__"] = failures
            service_state = _read_service_state(state_path)
            if service_state:
                child_cleanup = service_state.get("owner_cleanup")
                if not isinstance(child_cleanup, dict):
                    child_cleanup = {}
                process_stopped = process.poll() is not None
                parent_cleanup = {
                    "stop_requested": True,
                    "service_process_stopped": process_stopped,
                    "service_process_returncode": getattr(
                        process, "returncode", process.poll()
                    ),
                    "watchdog_fired": watchdog_fired.is_set(),
                    "owned_excel_cleanup": owned_cleanup,
                }
                child_complete = child_cleanup.get("complete") is True
                parent_complete = process_stopped and not watchdog_fired.is_set() and owned_cleanup["confirmed"]
                cleanup_complete = bool(child_complete and parent_complete)
                service_state["owner_cleanup"] = {
                    "owner": "workbook_service",
                    "child": child_cleanup,
                    "parent": parent_cleanup,
                    "complete": cleanup_complete,
                    "safe_to_retry": cleanup_complete,
                }
                service_state["safe_to_retry"] = cleanup_complete
                service_state.setdefault("watchdog_fired", watchdog_fired.is_set())
                records["__service_execution__"] = service_state
            mailbox_removed = False
            try:
                shutil.rmtree(mailbox)
                mailbox_removed = True
            except OSError as exc:
                # Cleanup cannot invalidate a completed, verified publication.
                with (output_root.parent / 'workbook-service.log').open('a', encoding='utf-8') as cleanup_log:
                    cleanup_log.write(f'Cleanup pending at {mailbox}: {exc}\n')
            if service_state:
                service_state.setdefault("owner_cleanup", {}).setdefault(
                    "parent", {}
                )["mailbox_removed"] = mailbox_removed
            if not mailbox_removed:
                service_state["owner_cleanup"]["complete"] = False
                service_state["owner_cleanup"]["safe_to_retry"] = False
                service_state["safe_to_retry"] = False
            if startup_error_event is not None:
                # The exception escapes this context after ``finally``.  Add
                # the same owner proof that is stored in service-state.json;
                # a dead worker alone is never enough to admit a retry.
                owner_cleanup = service_state.get("owner_cleanup") if service_state else None
                startup_error_event["owner_cleanup"] = owner_cleanup
                startup_error_event["safe_to_retry"] = (
                    service_state.get("safe_to_retry")
                    if isinstance(service_state, dict)
                    else None
                )
                startup_evidence = dict(startup_error_event.get("cause_evidence") or {})
                startup_evidence["retry_safety_owner"] = "workbook_service"
                startup_evidence["retry_safety_confirmed"] = (
                    startup_error_event["safe_to_retry"] is True
                )
                startup_error_event["cause_evidence"] = startup_evidence


def _terminate_workbook_service_process(process: subprocess.Popen) -> None:
    """Terminate only the service process and its children."""

    if process.poll() is not None:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill.exe", "/PID", str(process.pid), "/T", "/F"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
                creationflags=int(getattr(subprocess, "CREATE_NO_WINDOW", 0)),
            )
        except (OSError, subprocess.TimeoutExpired):
            pass
    else:
        try:
            os.killpg(os.getpgid(process.pid), 15)
        except (OSError, ProcessLookupError):
            pass
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        try:
            process.kill()
        except OSError:
            pass


def serve(mailbox, inputs, outputs, private, timeout, excel_recalculation_mode="off", state_path=None, scratch_root=None, task_excel_host=None):
    import tableflow
    tableflow.__path__.insert(0, str(Path(__file__).resolve().parents[2]))
    from tableflow.processing.runtime.workbook_contract import (
        WorkbookProtocolError,
        require_strict_bool,
    )
    from tableflow.processing.runtime.workbook_operations import WorkbookOperations
    from tableflow.processing.runtime.workbook_evidence_store import WorkbookEvidenceStore
    from tableflow.processing.runtime.excel_recalculation import (
        _open_excel_application, _excel_host_lock, find_microsoft_excel, _excel_open_path,
        _clear_recalculation_scheduler_flags, _retry_excel_call, _timed_excel_action,
        _confirm_owned_cleanup, _read_owned_pid_file,
        _reassert_hidden,
        _saved_calculation_policy, _restore_saved_calculation_policy,
        _apply_workbook_iteration_settings,
        calculate_open_workbook, inspect_recalculated_formula_values)
    from tableflow.processing.runtime.excel_recalculation import (
        _acquire_excel_application, _verify_task_excel_idle, _invalidate_task_excel)
    import pythoncom
    import win32com.client
    pythoncom.CoInitialize()
    state_path = Path(state_path) if state_path else Path(private) / "service-state.json"
    _write_service_state(state_path, stage="service_ready", side_effects="none")
    app = book = lock = api = None
    records = {}
    # The service owns one reader cache for its whole lifetime.  A committed
    # workbook is inspected from the saved private copy, not from the live COM
    # object, so the public state is about bytes that can actually be published.
    evidence_store = WorkbookEvidenceStore()
    poisoned = False
    poison_cause = None
    service_failures: list[dict[str, Any]] = []
    service_failure_path = Path(private) / "service-failures.json"

    def persist_service_failures() -> None:
        """Durably retain request failures until the owning runner reads them."""

        temporary = service_failure_path.with_suffix(".tmp")
        temporary.write_text(
            json.dumps(service_failures, ensure_ascii=False, default=str),
            encoding="utf-8",
        )
        temporary.replace(service_failure_path)
    recalc_mode = str(excel_recalculation_mode or "off").strip().casefold()
    if recalc_mode not in {"off", "auto", "required"}:
        recalc_mode = "off"
    workbook_generation = 0
    # Revision -1 means the first read also crosses the barrier.  The previous
    # service left Excel in its normal automatic mode, so an untouched formula
    # must not regress to a stale cached value merely because WBC uses manual
    # mode while it owns the transaction.
    read_calculation_state = {"last_revision": -1}
    read_calculation_barriers = []
    from tableflow.processing.runtime.workbook_contract import WORKBOOK_PARAMETER_CONTRACTS
    allowed = {'read', 'read_facts', 'write', 'edit_axis', 'sheets', 'add_sheet', 'copy_range',
               'pivot', 'chart', 'update_chart', 'chart_info', 'format', 'format_info', 'objects', 'filter',
               'observe'}
    # The private IPC is an ABI, not a Python ``**kwargs`` escape hatch. Keep
    # the parameter table next to the dispatch allow-list so a typo is
    # rejected before the backend can perform any work. Operation-specific
    # validation (range/shape/Excel semantics) remains in WorkbookOperations.
    parameter_contracts = WORKBOOK_PARAMETER_CONTRACTS
    try:
        # The service lifetime follows its owning script. Individual native
        # requests are bounded by the parent watchdog; idle time between valid
        # requests is not a stuck Excel operation.
        while not (mailbox / 'stop').exists():
            requests = list(mailbox.glob('*.request'))
            if not requests:
                time.sleep(.05)
                continue
            for request in requests:
                request_id = request.stem
                method = "<invalid>"
                params = {}
                operation_result = None
                lifecycle_started = False
                prior_request_state = _read_service_state(state_path)
                try:
                    # This is intentionally before *all* request parsing. A
                    # malformed envelope or unknown method belongs to this
                    # request, not to the preceding successful mutation.
                    _begin_request_boundary(api)
                    if request.is_symlink() or request.stat().st_size > 16000000:
                        raise WorkbookProtocolError(
                            'invalid_request',
                            'Invalid or oversized request',
                            operation=method,
                            request_id=request_id,
                        )
                    payload = json.loads(request.read_text(encoding='utf-8'))
                    if not isinstance(payload, dict):
                        raise WorkbookProtocolError(
                            'invalid_envelope',
                            'Workbook request must be an object',
                            operation=method,
                            request_id=request_id,
                        )
                    unknown_envelope_fields = sorted(
                        set(payload) - {'request_id', 'method', 'params'}
                    )
                    if unknown_envelope_fields:
                        raise WorkbookProtocolError(
                            'unknown_envelope_field',
                            'Unknown workbook request field(s): '
                            + ', '.join(unknown_envelope_fields),
                            operation=method,
                            request_id=request_id,
                            details={
                                'unknown': unknown_envelope_fields,
                                'allowed': ['method', 'params', 'request_id'],
                            },
                        )
                    raw_request_id = payload.get('request_id', request_id)
                    if not isinstance(raw_request_id, str) or not raw_request_id.strip():
                        raise WorkbookProtocolError(
                            'invalid_request_id',
                            'request_id must be a non-empty string',
                            operation=method,
                            request_id=request_id,
                        )
                    request_id = raw_request_id.strip()
                    method = payload.get('method')
                    params = payload.get('params')
                    if not isinstance(method, str) or not method.strip():
                        raise WorkbookProtocolError(
                            'invalid_method',
                            'method must be a non-empty string',
                            operation="<invalid>",
                            request_id=request_id,
                        )
                    method = method.strip()
                    _write_service_state(
                        state_path,
                        stage=("input_open" if method == "open" else "publication" if method == "close" else "workbook_operation"),
                        active_request_id=request_id,
                        active_method=method,
                        # Merely accepting an envelope has no side effect.
                        # Later lifecycle publications record open/private
                        # mutation/save facts at the exact boundary.
                        side_effects="none",
                    )
                    operation_started = time.monotonic()
                    print(f'operation start: {method} monotonic={operation_started:.3f}', flush=True)
                    if not isinstance(params, dict):
                        raise WorkbookProtocolError(
                            'invalid_params',
                            'Parameters must be an object',
                            operation=method,
                            request_id=request_id,
                        )
                    if method not in parameter_contracts:
                        # Unknown methods are a pure protocol validation
                        # failure.  They must not poison an otherwise usable
                        # workbook or be mistaken for a business/script
                        # execution error.
                        raise WorkbookProtocolError(
                            'unknown_method',
                            f'Unknown workbook method: {method}',
                            operation=method,
                            request_id=request_id,
                            details={
                                'allowed': sorted(parameter_contracts),
                            },
                        )
                    contract = parameter_contracts.get(method)
                    if contract is not None:
                        allowed_params, required_params = contract
                        unknown_params = sorted(set(params) - allowed_params)
                        if unknown_params:
                            raise WorkbookProtocolError(
                                'unknown_parameter',
                                'Unknown workbook parameter(s): ' + ', '.join(unknown_params),
                                operation=method,
                                request_id=request_id,
                                details={
                                    'unknown': unknown_params,
                                    'allowed': sorted(allowed_params),
                                },
                            )
                        missing_params = sorted(set(required_params) - set(params))
                        if missing_params:
                            raise WorkbookProtocolError(
                                'missing_parameter',
                                'Missing workbook parameter(s): ' + ', '.join(missing_params),
                                operation=method,
                                request_id=request_id,
                                details={'missing': missing_params},
                            )
                    if method == 'open':
                        if book is not None:
                            raise WorkbookProtocolError('workbook_already_open', 'Close the current workbook first')
                        source = safe_source_name(inputs, outputs, params['input_name'], scratch_root=scratch_root)
                        destination = safe_destination_name(outputs, params['output_name'], scratch_root=scratch_root)
                        if source == destination:
                            raise WorkbookProtocolError(
                                'input_output_same_file',
                                'Input and output must be different files',
                                operation=method,
                                request_id=request_id,
                            )
                        if destination.exists():
                            raise WorkbookProtocolError('output_exists', 'Output already exists; choose a new name')
                        if not source.exists():
                            raise WorkbookProtocolError('input_not_found', 'Input workbook does not exist')
                        if source.suffix.lower() != destination.suffix.lower():
                            raise WorkbookProtocolError('format_mismatch', 'Preserve workbook format')
                        if app is None:
                            lifecycle_started = True
                            _write_service_state(
                                state_path, stage="admission_wait",
                                active_request_id=request_id, active_method=method,
                                side_effects="none",
                            )
                            queue_started = time.monotonic()
                            lock = _excel_host_lock(timeout_sec=timeout); lock.__enter__()
                            print(f'excel queue_seconds={time.monotonic()-queue_started:.3f}', flush=True)
                            _write_service_state(
                                state_path, stage="excel_startup",
                                active_request_id=request_id, active_method=method,
                                side_effects="none",
                            )
                            startup_started = time.monotonic()
                            previous_host = task_excel_host
                            try:
                                app, _, task_excel_host = _timed_excel_action(
                                    'task_host_attach' if previous_host is not None else 'startup',
                                    lambda: _acquire_excel_application(win32com.client, find_microsoft_excel(),
                                        task_excel_host=previous_host, owned_pid_file=private/'owned.json',
                                        timeout_sec=min(5.,timeout)))
                            except BaseException:
                                if previous_host is not None:_invalidate_task_excel(previous_host)
                                raise
                            print(f'excel startup_seconds={time.monotonic()-startup_started:.3f}', flush=True)
                            app.Visible=False; app.DisplayAlerts=False; app.EnableEvents=False
                            app.AutomationSecurity=3; app.AskToUpdateLinks=False
                        staged = private / ('active' + source.suffix)
                        lifecycle_started = True
                        _write_service_state(
                            state_path, stage="input_open", active_request_id=request_id,
                            active_method=method, side_effects="unknown",
                        )
                        from tableflow.processing.runtime.ooxml_preflight import stage_public_input
                        input_preflight = stage_public_input(source, staged)
                        print(json.dumps({'event':'input_preflight','facts':input_preflight}), flush=True)
                        read_calculation_state = {"last_revision": -1}
                        read_calculation_barriers = []
                        if recalc_mode != "off":
                            # Match the isolated recalculation worker: clear
                            # scheduler flags only on the private copy and put
                            # Excel in manual mode before opening it.
                            _clear_recalculation_scheduler_flags(staged)
                            _retry_excel_call(
                                lambda: setattr(app, 'Calculation', -4135),
                                stage='manual_mode',
                            )
                        book = _timed_excel_action("open", lambda: app.Workbooks.Open(_excel_open_path(staged), UpdateLinks=0))
                        # Off mode still saves an Excel workbook. Application
                        # defaults/previous books must not replace its iteration
                        # semantics before edits and the first save.
                        _apply_workbook_iteration_settings(app, source, _retry_excel_call)
                        _normalize_private_sheet_selection(book, _retry_excel_call)
                        _reassert_hidden(app, book)
                        _write_service_state(
                            state_path, stage="workbook_operation",
                            active_request_id=request_id, active_method=method,
                            side_effects="private_open_workbook",
                        )
                        def ensure_read_calculated(revision):
                            nonlocal read_calculation_state
                            last_revision, report = _read_calculation_barrier(
                                app,
                                book,
                                staged,
                                recalc_mode,
                                timeout,
                                revision,
                                read_calculation_state["last_revision"],
                                calculate_open_workbook,
                                _retry_excel_call,
                            )
                            if report is not None:
                                read_calculation_state["last_revision"] = last_revision
                                read_calculation_barriers.append(
                                    {"revision": last_revision, **report}
                                )
                            return {
                                'mode': recalc_mode,
                                'workbook_revision': revision,
                                'recalculated_for_revision': (
                                    last_revision if last_revision >= 0 else None
                                ),
                            }

                        api = WorkbookOperations(
                            book,
                            _timed_excel_action,
                            before_read=ensure_read_calculated,
                            artifact_name=destination.name,
                        )
                        poisoned = False
                        poison_cause = None
                        workbook_generation += 1
                        result = {
                            'sheets': api.sheets(),
                            'input_path': str(source),
                            'output_path': str(destination),
                            'workbook_version': f'session:{workbook_generation}:rev:0',
                            'workbook_revision': 0,
                        }
                    elif method == 'close':
                        if book is None:
                            raise WorkbookProtocolError('workbook_not_open', 'No open workbook')
                        commit = require_strict_bool(params.get('commit'), 'commit', default=False)
                        if commit and poisoned:
                            raise WorkbookTransactionInvalid(poison_cause)
                        closed_revision = api.workbook_revision
                        closed_version = f'session:{workbook_generation}:rev:{closed_revision}'
                        recalculation = {}
                        lifecycle_started = True
                        if commit:
                            _write_service_state(
                                state_path, stage="calculation",
                                active_request_id=request_id, active_method=method,
                                side_effects="private_modified_workbook",
                            )
                            recalculation = _calculate_and_capture(
                                app, book, staged, source, recalc_mode, timeout,
                                _retry_excel_call, inspect_recalculated_formula_values,
                                calculate_open_workbook,
                                focus_ranges=_operation_focus_ranges(api.receipts),
                                stage_callback=lambda stage: _write_service_state(
                                    state_path,
                                    stage=stage,
                                    active_request_id=request_id,
                                    active_method=method,
                                    side_effects="private_modified_workbook",
                                ),
                            )
                            if recalculation.get('status') == 'not_needed' and not recalculation.get('saved'):
                                book.Save()
                                recalculation['saved'] = True
                            if recalculation.get('saved') is False:
                                raise RuntimeError(
                                    'Workbook changes could not be saved after Excel calculation failure'
                                )
                            _write_service_state(
                                state_path, stage="save",
                                active_request_id=request_id, active_method=method,
                                side_effects="private_saved_workbook",
                            )
                        _timed_excel_action("close", lambda: book.Close(SaveChanges=False)); book = None
                        if commit:
                            _restore_saved_calculation_policy(staged, _saved_calculation_policy(source))
                            _write_service_state(
                                state_path, stage="publication",
                                active_request_id=request_id, active_method=method,
                                side_effects="private_saved_workbook",
                            )
                            # Save the private script draft; never change input.
                            # CandidateProbe publishes only after the whole script.
                            # Same-volume temporary followed by exclusive hard-link
                            # publication: never expose a partly copied XLSX.
                            with tempfile.NamedTemporaryFile(dir=destination.parent, suffix='.tmp', delete=False) as stream:
                                pending = Path(stream.name)
                                with staged.open('rb') as origin: shutil.copyfileobj(origin, stream)
                            try: os.link(pending, destination)
                            finally: pending.unlink(missing_ok=True)
                            try:
                                saved_state = evidence_store.inspect_objects(
                                    staged,
                                    kind='directory',
                                    limit=20,
                                    version_bound_to='saved_candidate',
                                    include_state=True,
                                    property_limit=3,
                                )
                            except Exception as exc:
                                # A state-reader failure is an observation gap,
                                # not a failed write or a reason to rerun it.
                                saved_state = {
                                    'schema_version': 'dataflow.processing.workbook_state.v1',
                                    'status': 'unavailable',
                                    'source': 'saved_ooxml',
                                    'version_bound_to': 'saved_candidate',
                                    'kind': 'directory',
                                    'objects': [],
                                    'total_count': 0,
                                    'truncated': False,
                                    'supported_kinds': [],
                                    'supported_fields': [],
                                    'message': f'state read unavailable: {type(exc).__name__}',
                                }
                            operation_events = list(api.receipts)
                            draft_record = {
                                'source': source.name,
                                'workbook_version': (
                                    f'session:{workbook_generation}:rev:{api.workbook_revision}'
                                ),
                                'workbook_revision': api.workbook_revision,
                                # ``operations`` remains an internal compatibility
                                # field.  Model-facing receipts use the explicit
                                # event/state names below.
                                'operations': operation_events,
                                'operation_events': operation_events,
                                'read_calculation_barriers': list(read_calculation_barriers),
                                'state': saved_state,
                                'excel_recalculation': recalculation,
                                'sha256': hashlib.sha256(destination.read_bytes()).hexdigest(),
                            }
                            if destination.is_relative_to(outputs.resolve()):
                                records[destination.name] = draft_record
                            else:
                                # Internal drafts are not output candidates and
                                # cannot lend cached state to a same-named final
                                # file. Retain their evidence privately only.
                                records.setdefault('__scratch_drafts__', []).append({
                                    'path': str(destination), **draft_record,
                                })
                            (private / 'records.json').write_text(json.dumps(records), encoding='utf-8')
                        result = {
                            'published': commit,
                            # ``published`` historically means the output path
                            # exists. Retain that ABI, make its scope explicit.
                            'publication_scope': 'script_draft',
                            'immutable_candidate': False,
                            'output_path': str(destination),
                            'workbook_revision': closed_revision,
                            'workbook_version': closed_version,
                            'operation_events': list(api.receipts),
                            # Keep the script-side receipt ABI for existing
                            # callers.  Public model receipts project this as
                            # ``operation_events`` and never call it state.
                            'operations': list(api.receipts),
                        }
                        if commit:
                            result['state'] = draft_record.get('state')
                            result['excel_recalculation'] = draft_record.get('excel_recalculation', {})
                            result['read_calculation_barriers'] = list(read_calculation_barriers)
                            result['workbook_version'] = draft_record.get('workbook_version')
                        api = None  # Release the closed workbook's COM reference.
                    elif method in allowed:
                        if book is None:
                            raise WorkbookProtocolError('workbook_not_open', 'No open workbook')
                        if poisoned:
                            raise WorkbookTransactionInvalid(poison_cause)
                        api.begin_operation(method)
                        from tableflow.processing.runtime.workbook_operations import normalize_operation_addresses
                        params = normalize_operation_addresses(method, params)
                        result = getattr(api, method)(**params)
                        operation_result = getattr(api, 'last_operation_result', None)
                        if isinstance(result, dict):
                            result.setdefault('workbook_revision', api.workbook_revision)
                            result.setdefault(
                                'workbook_version',
                                f'session:{workbook_generation}:rev:{api.workbook_revision}',
                            )
                    else:
                        raise WorkbookProtocolError('unknown_method', 'Unknown workbook operation')
                    response_revision = getattr(api, 'workbook_revision', None)
                    if response_revision is None and isinstance(result, dict):
                        response_revision = result.get('workbook_revision')
                    response_phase = (
                        'lifecycle'
                        if method in {'open', 'close'}
                        else 'read'
                        if method in {'read', 'read_facts', 'sheets', 'objects', 'chart_info', 'format_info', 'observe'}
                        else getattr(api, 'operation_phase', '') or 'completed'
                    )
                    response = {
                        'ok': True,
                        'request_id': request_id,
                        'method': method,
                        'workbook_revision': response_revision,
                        'phase': response_phase,
                        'result': result,
                        # Native operation state is a separate additive field.
                        # Existing result shapes remain unchanged; clients that
                        # understand the observation ABI may consume this live
                        # state without treating it as a correctness verdict.
                        'operation_result': (
                            operation_result
                            if isinstance(operation_result, dict)
                            else None
                        ),
                    }
                    _write_service_state(
                        state_path,
                        stage="service_ready",
                        state="ready",
                        side_effects=(
                            "durable_candidate"
                            if method == "close"
                            and isinstance(result, dict)
                            and bool(result.get("published"))
                            else "none"
                        ),
                        last_completed_request_id=request_id,
                        last_completed_method=method,
                    )
                    print(f'operation done: {method} seconds={time.monotonic()-operation_started:.3f}', flush=True)
                except Exception as exc:
                    import traceback
                    traceback.print_exc()
                    error_details, poisoned = _service_error_details(
                        exc,
                        method=method,
                        request_id=request_id,
                        api=api,
                        poisoned=poisoned,
                        parameter_names=list(params) if isinstance(params, dict) else [],
                        lifecycle_started=lifecycle_started,
                        request_stage=str(_read_service_state(state_path).get('stage') or ''),
                    )
                    if poisoned and poison_cause is None:
                        poison_cause = dict(error_details)
                    response = {
                        'ok': False,
                        'request_id': request_id,
                        'method': method,
                        'error': f'{type(exc).__name__}: {exc}',
                        'error_details': error_details,
                    }
                    _write_service_state(
                        state_path,
                        stage=str(error_details.get("phase") or "workbook_operation"),
                        state="failed",
                        code=str(error_details.get("code") or "workbook_operation_failed"),
                        origin=str(error_details.get("origin") or "unknown"),
                        side_effects=str(error_details.get("side_effects") or "unknown"),
                        recovery_action=("none" if error_details.get("model_actionable") is True else "wait_operator"),
                        termination_kind="error",
                        model_actionable=error_details.get("model_actionable"),
                        active_request_id=request_id,
                        active_method=method,
                        cause_evidence={
                            **dict(error_details.get("cause_evidence") or {}),
                            **({
                                "native_exception": dict(
                                    (error_details.get("details") or {}).get(
                                        "native_exception"
                                    )
                                )
                            } if isinstance(
                                (error_details.get("details") or {}).get(
                                    "native_exception"
                                ),
                                dict,
                            ) else {}),
                            "error_type": type(exc).__name__,
                            "message": str(error_details.get("message") or exc)[:400],
                            "request_id": request_id,
                            "method": method,
                            "service_request_failed": True,
                            "response_status": "pending",
                        },
                    )
                    service_failures.append({
                        "schema_version": "tableflow.processing.execution-event.v2",
                        "stage": str(error_details.get("phase") or "workbook_operation"),
                        "code": str(error_details.get("code") or "workbook_operation_failed"),
                        "state": "failed",
                        "origin": str(error_details.get("origin") or "unknown"),
                        "model_actionable": error_details.get("model_actionable"),
                        "termination_kind": "error",
                        "effects": {
                            "request": str(error_details.get("side_effects") or "unknown"),
                            "session": "unknown",
                            "script": "started_unknown",
                        },
                        "recovery_action": (
                            "none"
                            if error_details.get("model_actionable") is True
                            else "wait_operator"
                        ),
                        "safe_to_retry": None,
                        "active_request_id": request_id,
                        "active_method": method,
                        "cause_evidence": {
                            **dict(error_details.get("cause_evidence") or {}),
                            **({
                                "native_exception": dict(
                                    (error_details.get("details") or {}).get(
                                        "native_exception"
                                    )
                                )
                            } if isinstance(
                                (error_details.get("details") or {}).get(
                                    "native_exception"
                                ),
                                dict,
                            ) else {}),
                            "error_type": type(exc).__name__,
                            "message": str(error_details.get("message") or exc)[:400],
                            "request_id": request_id,
                            "method": method,
                            "service_request_failed": True,
                            "response_status": "pending",
                        },
                    })
                    try:
                        persist_service_failures()
                    except OSError:
                        # The primary service error remains visible in
                        # service-state.json; the owning runner will mark
                        # causality as unproven if this durable history is
                        # unavailable.
                        pass
                _retain_failure_during_rollback(
                    state_path, prior_request_state, method, params, response,
                )
                path = request.with_suffix('.response'); temporary = request.with_suffix('.reply')
                temporary.write_text(json.dumps(response, default=str, allow_nan=False), encoding='utf-8')
                temporary.replace(path); request.unlink()
                if not response.get("ok"):
                    # The response is now visible to the generated-code
                    # client.  This is service evidence only; the client adds
                    # a compact marker to an uncaught exception so the owner
                    # can prove whether this failure caused process exit.
                    current = _read_service_state(state_path)
                    evidence = dict(current.get("cause_evidence") or {})
                    evidence.update({
                        "request_id": request_id,
                        "method": method,
                        "service_request_failed": True,
                        "response_status": "delivered",
                    })
                    _write_service_state(
                        state_path,
                        stage=str(current.get("stage") or "workbook_operation"),
                        state="failed",
                        code=str(current.get("code") or "workbook_operation_failed"),
                        origin=str(current.get("origin") or "unknown"),
                        side_effects=str(current.get("side_effects") or "unknown"),
                        recovery_action=str(current.get("recovery_action") or "wait_operator"),
                        termination_kind=str(current.get("termination_kind") or "error"),
                        model_actionable=current.get("model_actionable"),
                        active_request_id=request_id,
                        active_method=method,
                        cause_evidence=evidence,
                    )
                    if service_failures:
                        service_failures[-1]["cause_evidence"] = evidence
                        try:
                            persist_service_failures()
                        except OSError:
                            pass
    finally:
        # The service, not the generated process, owns this cleanup decision.
        # Record each release step explicitly; a return code alone cannot
        # prove that Excel and the IPC lock are safe for another attempt.
        cleanup = {
            "owner": "workbook_service",
            "workbook_close": "not_needed",
            "excel_quit": "not_needed",
            "host_lock_release": "not_needed",
            "com_uninitialize": "unknown",
        }
        if task_excel_host is not None:
            cleanup['lifecycle_scope'] = 'workbook_transaction'
            cleanup['application_owner'] = 'task_excel_host'
        cleanup_errors: list[dict[str, str]] = []
        if book is not None:
            try:
                book.Close(SaveChanges=False)
                cleanup["workbook_close"] = "ok"
            except Exception as exc:
                cleanup["workbook_close"] = "failed"
                cleanup_errors.append({
                    "step": "workbook_close",
                    "error_type": type(exc).__name__,
                })
        if app is not None:
            api = book = None
            try:
                if task_excel_host is None:
                    app.Quit()
                    cleanup["excel_quit"] = "ok"
                else:
                    _verify_task_excel_idle(app, task_excel_host)
                    cleanup['excel_quit'] = 'deferred_to_task_owner'
                    cleanup['task_host_release'] = 'ok'
            except Exception as exc:
                cleanup["excel_quit"] = "failed"
                cleanup_errors.append({
                    "step": "excel_quit",
                    "error_type": type(exc).__name__,
                })
            app = None
        try:
            pythoncom.CoUninitialize()
            cleanup["com_uninitialize"] = "ok"
        except Exception as exc:
            cleanup["com_uninitialize"] = "failed"
            cleanup_errors.append({
                "step": "com_uninitialize",
                "error_type": type(exc).__name__,
            })
        owned_cleanup = _confirm_owned_cleanup(_read_owned_pid_file(Path(private) / "owned.json"))
        if task_excel_host is not None and cleanup_errors:
            owned_cleanup = _invalidate_task_excel(task_excel_host)
        cleanup["owned_excel_cleanup"] = owned_cleanup
        if not owned_cleanup["confirmed"]:
            cleanup_errors.append({"step": "owned_excel_exit", "error_type": "CleanupUnconfirmed"})
        if lock is not None:
            try:
                lock.__exit__(None, None, None)
                cleanup["host_lock_release"] = "ok"
            except Exception as exc:
                cleanup["host_lock_release"] = "failed"
                cleanup_errors.append({
                    "step": "host_lock_release",
                    "error_type": type(exc).__name__,
                })
        cleanup["errors"] = cleanup_errors
        cleanup_complete = not cleanup_errors
        cleanup["complete"] = cleanup_complete
        cleanup["safe_to_retry"] = cleanup_complete
        prior = _read_service_state(state_path)
        cleanup["request_id"] = str(
            prior.get("active_request_id")
            or prior.get("last_completed_request_id")
            or ""
        )
        cleanup["method"] = str(
            prior.get("active_method")
            or prior.get("last_completed_method")
            or ""
        )
        prior_state = str(prior.get("state") or "unknown")
        preserved = {
            key: value
            for key, value in prior.items()
            if key not in {
                "schema_version", "updated_monotonic", "effects", "stage", "state",
                "side_effects",
            }
        }
        preserved["owner_cleanup"] = cleanup
        if prior_state in {"failed", "interrupted"}:
            # Retain the request's primary error while attaching the owner's
            # cleanup proof.  This is the fact the parent uses for retry
            # safety; it does not promote the request to success.
            try:
                _write_service_state(
                    state_path,
                    stage=str(prior.get("stage") or "cleanup"),
                    state=prior_state,
                    side_effects=str(prior.get("side_effects") or "unknown"),
                    **preserved,
                )
            except OSError:
                pass
        else:
            try:
                _write_service_state(
                    state_path,
                    stage="completed" if cleanup_complete else "cleanup",
                    state="completed" if cleanup_complete else "failed",
                    side_effects=str(prior.get("side_effects") or "none"),
                    last_completed_request_id=prior.get("last_completed_request_id"),
                    last_completed_method=prior.get("last_completed_method"),
                    owner_cleanup=cleanup,
                    safe_to_retry=cleanup_complete,
                )
            except OSError:
                pass
        try:
            persist_service_failures()
        except OSError:
            pass


def _calculate_and_capture(
    app,
    book,
    staged: Path,
    source: Path,
    mode: str,
    timeout: int,
    retry_call,
    inspect_values,
    calculate_fn=None,
    focus_ranges=(),
    stage_callback=None,
) -> dict:
    """Calculate and inspect candidate/input copies while one Excel app lives.

    A receipt is ``available`` only when both the candidate and a private copy
    of the original input have completed the shared calculation protocol and both
    saved-file scans completed without truncation. Candidate bytes can still
    be published as ``incomplete`` when the input comparison is unavailable;
    that is evidence-limited, not a business correctness verdict.
    """

    receipt_schema = "dataflow.processing.excel_recalculation_receipt.v2"
    scope = "same_private_excel_session"
    from tableflow.processing.runtime.excel_recalculation import (
        _clear_recalculation_scheduler_flags,
        _excel_open_path,
        _reassert_hidden,
        _saved_calculation_policy, _restore_saved_calculation_policy,
    )
    notify_stage = stage_callback if callable(stage_callback) else (lambda _stage: None)
    if calculate_fn is None:
        from tableflow.processing.runtime.excel_recalculation import (
            calculate_open_workbook as calculate_fn,
        )
    if mode == "off":
        notify_stage("save")
        book.Save()
        return {
            "schema_version": receipt_schema,
            "status": "disabled",
            "engine": "microsoft_excel",
            "scope": scope,
            "candidate_saved": True,
            "saved": True,
            "coverage_complete": False,
            "input_baseline": {"status": "not_attempted"},
        }
    if mode == "auto":
        # The staged path can lag behind in-memory COM edits. Persist once
        # before scanning so a new formula/object cannot be missed.
        try:
            notify_stage("save")
            retry_call(lambda: book.Save(), stage="pre_calculation_save")
        except Exception as exc:
            return {
                "schema_version": receipt_schema,
                "status": "failed",
                "engine": "microsoft_excel",
                "scope": scope,
                "reason": f"pre_calculation_save_failed:{type(exc).__name__}:{str(exc)[:240]}",
                "candidate_saved": False,
                "saved": False,
                "coverage_complete": False,
                "input_baseline": {"status": "not_attempted"},
            }
        if not _workbook_requires_calculation(staged):
            return {
                "schema_version": receipt_schema,
                "status": "not_needed",
                "engine": "none",
                "reason": "complete_package_scan_no_formula_or_calculation_object",
                "scope": scope,
                "candidate_saved": True,
                "saved": True,
                "calculation_required": False,
                "coverage_complete": True,
                "input_baseline": {"status": "not_needed"},
            }

    started = time.monotonic()
    method = "full_rebuild" if mode == "required" else "automatic"
    candidate_calculation: dict[str, Any] = {}
    try:
        notify_stage("calculation")
        candidate_calculation = calculate_fn(
            app,
            book,
            staged,
            calculation_method=method,
            timeout_sec=timeout,
            retry_call=retry_call,
        )
        notify_stage("save")
        retry_call(lambda: book.Save(), stage="save_candidate")
    except Exception as exc:
        # Keep a valid edited candidate when calculation is unavailable. If
        # the best-effort save fails, stale staged bytes must not be published.
        saved = False
        save_error = ""
        try:
            # This is deliberately a direct best-effort save.  The retry
            # callback may itself represent a failed calculation stage; a
            # valid edited artifact is still publishable as unverified.
            notify_stage("save")
            book.Save()
            saved = True
        except Exception as save_exc:
            save_error = f"; save_after_failure={type(save_exc).__name__}:{str(save_exc)[:160]}"
        return {
            "schema_version": receipt_schema,
            "status": "failed",
            "engine": "microsoft_excel",
            "calculation_method": method,
            "scope": scope,
            "reason": f"excel_calculation_failed:{type(exc).__name__}:{str(exc)[:240]}{save_error}",
            "calculation_seconds": round(time.monotonic() - started, 3),
            "candidate_saved": saved,
            "saved": saved,
            "coverage_complete": False,
            "input_baseline": {"status": "not_attempted"},
        }

    # Enumerate formulas and caches from the candidate itself, not the input.
    # This preserves newly-created formulas and formulas shifted by inserts.
    try:
        notify_stage("observation")
        if focus_ranges:
            try:
                candidate_report = inspect_values(
                    staged,
                    staged,
                    focus_ranges=focus_ranges,
                )
            except TypeError as exc:
                # Keep the helper injectable for older offline fakes while
                # requiring the production inspector to support the scope.
                if "focus_ranges" not in str(exc):
                    raise
                candidate_report = inspect_values(staged, staged)
        else:
            candidate_report = inspect_values(staged, staged)
    except Exception as exc:
        candidate_report = {
            "formula_cell_count": 0,
            "formula_error_cells": [],
            "calculated_values": [],
            "scan_truncated": False,
            "scan_error": f"candidate_scan_failed:{type(exc).__name__}:{str(exc)[:200]}",
        }

    # Recalculate a private copy of the original input in the same Excel app.
    # A pre-existing formula cache is not an equivalent baseline.
    baseline = staged.with_name(f"input-baseline{source.suffix}")
    baseline_book = None
    baseline_calculation: dict[str, Any] = {}
    baseline_reason = ""
    baseline_sha256 = ""
    source_report: dict[str, Any] = {}
    try:
        from tableflow.processing.runtime.ooxml_preflight import stage_public_input
        stage_public_input(source, baseline)
        # Use the same private-copy scheduler preparation as the candidate.
        # ForceFullCalculation can leave application state permanently pending;
        # clearing it is safe only together with an explicit full calculation
        # below, never by trusting the original cached values.
        _clear_recalculation_scheduler_flags(baseline)
        retry_call(lambda: setattr(app, "Calculation", -4135), stage="manual_mode")
        workbooks = getattr(app, "Workbooks", None)
        if workbooks is None:
            raise RuntimeError("Excel application does not expose Workbooks for input baseline")
        notify_stage("input_baseline_open")
        baseline_book = retry_call(
            lambda: workbooks.Open(_excel_open_path(baseline), UpdateLinks=0),
            stage="open_input_baseline",
        )
        _reassert_hidden(app, baseline_book)
        notify_stage("calculation")
        baseline_calculation = calculate_fn(
            app,
            baseline_book,
            baseline,
            calculation_method="full_rebuild" if mode == "required" else "full",
            timeout_sec=timeout,
            retry_call=retry_call,
        )
        notify_stage("save")
        retry_call(lambda: baseline_book.Save(), stage="save_input_baseline")
        baseline_sha256 = hashlib.sha256(baseline.read_bytes()).hexdigest()
        notify_stage("observation")
        source_report = inspect_values(baseline, baseline)
    except Exception as exc:
        baseline_reason = f"input_baseline_unavailable:{type(exc).__name__}:{str(exc)[:240]}"
    finally:
        if baseline_book is not None:
            try:
                retry_call(
                    lambda: baseline_book.Close(SaveChanges=False),
                    stage="close_input_baseline",
                )
                _restore_saved_calculation_policy(baseline, _saved_calculation_policy(source))
                baseline_sha256 = hashlib.sha256(baseline.read_bytes()).hexdigest()
            except Exception:
                # Never reuse an identity whose close/policy restoration failed.
                source_report = {}
                baseline_sha256 = ""
                baseline_reason = "input_baseline_close_or_policy_restore_failed"

    candidate_scan_complete = not bool(candidate_report.get("error_cells_truncated")) and not bool(candidate_report.get("scan_truncated")) and not bool(
        candidate_report.get("scan_error")
    )
    baseline_scan_complete = bool(source_report) and not bool(source_report.get("scan_truncated")) and not bool(source_report.get("error_cells_truncated"))
    baseline_status = "available" if baseline_scan_complete else "unavailable"
    status = "available" if candidate_scan_complete and baseline_scan_complete else "incomplete"
    reason = "" if status == "available" else baseline_reason or "candidate_evidence_incomplete"
    return {
        "schema_version": receipt_schema,
        "status": status,
        "engine": "microsoft_excel",
        "calculation_method": method,
        "scope": scope,
        "formula_cell_count": candidate_report.get("formula_cell_count"),
        "scan_truncated": bool(candidate_report.get("scan_truncated")),
        "error_cells_truncated": bool(candidate_report.get("error_cells_truncated")),
        "formula_error_cells": list(candidate_report.get("formula_error_cells") or [])[:200],
        "source_formula_error_cells": list(source_report.get("formula_error_cells") or [])[:200],
        "calculated_values": list(candidate_report.get("calculated_values") or [])[:40],
        "calculated_values_scope": "operation_ranges" if focus_ranges else "bounded_prefix",
        "focus_ranges": list(focus_ranges)[:200],
        "focus_ranges_truncated": len(list(focus_ranges)) > 200,
        "candidate_calculation": candidate_calculation,
        "input_baseline": {
            "status": baseline_status,
            "calculation": baseline_calculation,
            "formula_cell_count": source_report.get("formula_cell_count"),
            "scan_truncated": bool(source_report.get("scan_truncated")),
            "error_cells_truncated": bool(source_report.get("error_cells_truncated")),
            "formula_error_cells": list(source_report.get("formula_error_cells") or [])[:200],
            "artifact_sha256": baseline_sha256 or None,
            "reason": baseline_reason or None,
        },
        "coverage_complete": status == "available",
        "reason": reason or None,
        "calculation_seconds": round(time.monotonic() - started, 3),
        "authority": "calculated_values_from_same_private_excel_session_after_save",
        "candidate_saved": True,
        "saved": True,
    }


def _workbook_requires_calculation(path: Path) -> bool:
    """Conservative package scan; uncertainty keeps the calculation path."""

    try:
        with ZipFile(path) as archive:
            names = archive.namelist()
            if any(
                name.startswith(("xl/pivot", "xl/charts/", "xl/externalLinks/", "xl/queryTables/"))
                or name in {"xl/connections.xml", "xl/vbaProject.bin"}
                for name in names
            ):
                return True
            for name in names:
                if not (name.startswith("xl/worksheets/") and name.endswith(".xml")):
                    continue
                # Resolve XML local names instead of relying on a literal
                # prefix. Both default namespaces and prefixes such as
                # ``<s:f>`` are valid OOXML. A parse failure is conservative:
                # unknown package contents keep the calculation path enabled.
                try:
                    root = ElementTree.fromstring(archive.read(name))
                except ElementTree.ParseError:
                    return True
                if any(
                    str(node.tag).rsplit("}", 1)[-1] == "f"
                    for node in root.iter()
                ):
                    return True
            return False
    except (OSError, BadZipFile, KeyError):
        return True


if __name__ == '__main__':
    try:
        mode = sys.argv[6] if len(sys.argv) > 6 else "off"
        state_path = Path(sys.argv[7]) if len(sys.argv) > 7 else None
        scratch_root = Path(sys.argv[8]) if len(sys.argv) > 8 else None
        task_excel_host = Path(sys.argv[9]) if len(sys.argv) > 9 else None
        serve(*(Path(v) for v in sys.argv[1:5]), int(sys.argv[5]), mode, state_path, scratch_root, task_excel_host)
    except Exception as exc:
        (Path(sys.argv[1]) / 'fatal').write_text(f'Workbook service failed: {type(exc).__name__}: {exc}', encoding='utf-8')
        raise
