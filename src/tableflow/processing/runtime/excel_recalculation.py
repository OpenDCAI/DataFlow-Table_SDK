"""Optional Microsoft Excel recalculation on disposable workbook copies.

The Processing runtime keeps generated artifacts immutable.  This module opens
only caller-created copies in a private Excel automation process, refreshes the
formula cache, and returns bounded factual observations.  It never decides
whether a formula is the right business answer.
"""

from __future__ import annotations

import argparse
import contextlib
import csv
import ctypes
import copy
import json
import math
import os
import ntpath
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Iterator, Sequence

from openpyxl import Workbook, load_workbook
from openpyxl.utils.cell import range_boundaries


_FORMULA_ERROR_MARKERS = ("#REF!", "#VALUE!", "#NAME?", "#DIV/0!", "#NUM!", "#NULL!")
_SPREADSHEET_AUTOMATION_IMAGES = frozenset({"excel.exe", "et.exe"})


class _PrivateExcelOwnershipError(RuntimeError):
    """The returned COM object is proven not to be a new Harness-owned Excel."""


class _TaskExcelUnavailable(RuntimeError):
    """A verified task process could not supply a COM connection before work."""


class ExcelCalculationStalled(TimeoutError):
    """Automatic scheduling remained pending without observed calculation progress."""


def _exception_recovery_kind(exc, stage):
    if isinstance(exc, ExcelCalculationStalled):
        return 'automatic_calculation_never_started'
    codes = []
    for value in (getattr(exc, 'hresult', None), exc.args[0] if exc.args else None,
                  (getattr(exc, 'excepinfo', None) or (None,) * 6)[-1]):
        if isinstance(value, int):codes.append(value & 0xFFFFFFFF)
    if any(code in {0x80010108, 0x800AC472, 0x800706BA, 0x800706BE,
                    0x80010001, 0x8001010A} for code in codes):
        return 'transient_excel_com'
    if stage == 'iteration' and 0x800A03EC in codes:
        return 'iteration_setter_refused'
    return None


class TaskExcelHost:
    """One private Excel owner per task; leases contain no live business books.

    Only application startup is reused. Each borrower retains its existing
    workbook transaction, calculation, publication and cleanup protocol.
    Never persist this object or its COM identity into a resume checkpoint.
    """
    def __init__(self, root: Path):
        self.root = Path(root).resolve()
        self.process = self.directory = self.log = None

    def ensure(self, timeout: float) -> Path:
        if self.process is not None:
            if (self.process.poll() is None
                    and not (self.directory / 'invalid').exists()
                    and not (self.directory / 'stop').exists()):
                return self.directory
            self.close()
        self.directory = self.root / uuid.uuid4().hex
        self.directory.mkdir(parents=True)
        parent = _capture_owned_pid(os.getpid())
        _write_owned_pid_file(self.directory / 'parent.json', [parent])
        executable = find_microsoft_excel()
        if executable is None:
            raise RuntimeError('Microsoft Excel is unavailable')
        self.log = (self.directory / 'host.log').open('w', encoding='utf8')
        startupinfo = None
        if os.name == 'nt':
            startupinfo = subprocess.STARTUPINFO()
            startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            startupinfo.wShowWindow = subprocess.SW_HIDE
        try:
            self.process = subprocess.Popen([
                sys.executable, str(Path(__file__).resolve()), '--task-host-owner',
                str(self.directory), '--excel-exe', str(executable),
                '--calculation-timeout-sec', str(max(1, int(timeout)))],
                stdout=self.log, stderr=self.log, startupinfo=startupinfo, creationflags=0)
        except BaseException:
            self.log.close()
            self.log = None
            raise
        deadline = time.monotonic() + max(1, float(timeout))
        while time.monotonic() < deadline:
            if (self.directory / 'ready.json').is_file():
                return self.directory
            if self.process.poll() is not None:
                break
            time.sleep(.02)
        self.close()
        raise RuntimeError('Task Excel owner failed to become ready; no operation started')

    def close(self):
        if self.process is None:
            return
        (self.directory / 'stop').touch()
        try:
            self.process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            _invalidate_task_excel(self.directory)
            # Windows venv python.exe can be a launcher with a real Python
            # child. Reuse the existing owned-tree termination, not just the
            # launcher PID; otherwise a blocked COM owner could be orphaned.
            from .workbook_service import _terminate_workbook_service_process
            _terminate_workbook_service_process(self.process)
            self.process.wait(timeout=5)
        cleanup = _confirm_owned_cleanup(_read_owned_pid_file(self.directory / 'owned.json'))
        if not cleanup['confirmed']:
            # Retain the owner and its evidence until exit is confirmed. A
            # later ensure()/task-finally close() must retry verification,
            # not mistake a cleared process reference for successful cleanup.
            raise RuntimeError('Task Excel owner cleanup unconfirmed')
        self.log.close()
        self.process = self.log = None


def _invalidate_task_excel(directory):
    directory = Path(directory)
    (directory / 'invalid').touch()
    cleanup = _confirm_owned_cleanup(_read_owned_pid_file(directory / 'owned.json'))
    if not cleanup['confirmed']:
        _quarantine_owned_excel(_read_owned_pid_file(directory / 'owned.json'))
    return cleanup


def _borrow_task_excel(win32_client, executable, directory, *, timeout_sec=5.):
    """Caller MUST hold the host lock; bind by PID+creation+image+bootstrap."""
    directory = Path(directory)
    payload = json.loads((directory / 'ready.json').read_text(encoding='utf8'))
    identities = _read_owned_pid_file(directory / 'owned.json')
    if len(identities) != 1:
        raise _PrivateExcelOwnershipError('Task Excel requires one recorded OS identity')
    expected = identities[0]
    if ntpath.normcase(expected.image) != ntpath.normcase(str(Path(executable).resolve())):
        raise _PrivateExcelOwnershipError('Task Excel executable mismatch')
    bootstrap = Path(payload['bootstrap'])
    deadline = time.monotonic() + min(5., max(0., float(timeout_sec)))
    attempts = 0
    diagnostics = []

    def verify_identity():
        if (directory / 'invalid').exists() or (directory / 'stop').exists():
            raise _PrivateExcelOwnershipError('Task Excel owner is not reusable')
        try:
            actual = _capture_owned_pid(int(expected))
        except ProcessLookupError as exc:
            raise _TaskExcelUnavailable('Recorded task Excel has exited') from exc
        if not _same_identity(expected, actual):
            raise _PrivateExcelOwnershipError('Task Excel OS identity changed')

    try:
        while True:
            attempts += 1
            verify_identity()
            try:
                app = _find_excel_application_by_window(win32_client, executable,
                    eligible_pids={int(expected)}, diagnostics=diagnostics)
                # COM proxies must not be tested for Python truthiness.
                if app is None:
                    app = _find_running_excel_application(win32_client, executable,
                        eligible_pids={int(expected)}, bootstrap_path=bootstrap, diagnostics=diagnostics)
                if app is not None:
                    if _excel_process_id(app) != int(expected):
                        raise _PrivateExcelOwnershipError('Task Excel COM PID mismatch')
                    if not _application_has_bootstrap(app, bootstrap):
                        raise _PrivateExcelOwnershipError('Task Excel private bootstrap missing')
                    _verify_task_excel_idle(app, directory)
                    verify_identity()  # Recheck creation time after COM discovery.
                    # Safe idempotent configuration only; no business book opened.
                    for name, value in payload['settings'].items():
                        setattr(app, name, value)
                    app.CutCopyMode = False
                    app.Visible = False
                    _record_task_excel_borrow(directory, 'ok', attempts, diagnostics)
                    _record_runtime_timing({'event':'excel_task_host_reused', 'owner_pid':int(expected)})
                    return app, 'verified_task_excel_reuse'
            except _PrivateExcelOwnershipError:
                raise
            except Exception as exc:
                _lookup_diagnostic(diagnostics, 'borrow_validation_or_configuration', exc)
                if _exception_recovery_kind(exc, 'attach') != 'transient_excel_com':
                    raise
            if time.monotonic() >= deadline:
                raise _TaskExcelUnavailable('Task Excel COM discovery timed out before opening a business workbook')
            time.sleep(min(.1, max(0., deadline-time.monotonic())))
    except BaseException as exc:
        _record_task_excel_borrow(directory, 'failed', attempts, diagnostics, exc)
        raise


def _lookup_diagnostic(diagnostics, stage, exc):
    event = {'stage':stage, 'error_type':type(exc).__name__, 'message':str(exc)[:700]}
    code = getattr(exc, 'hresult', None)
    if isinstance(code, int):event['hresult_hex']=f'0x{code & 0xffffffff:08X}'
    if diagnostics is not None and len(diagnostics)<64:diagnostics.append(event)
    _record_runtime_timing({'event':'excel_lookup_error', **event})


def _record_task_excel_borrow(directory, outcome, attempts, diagnostics, exc=None):
    event = {'event':'excel_task_host_borrow', 'outcome':outcome, 'attempts':attempts,
             'discovery_errors':diagnostics, 'business_workbook_opened':False}
    if exc is not None:event.update(error_type=type(exc).__name__, error=str(exc))
    _record_runtime_timing(event)
    try:
        (Path(directory)/f'borrow-{uuid.uuid4().hex}.json').write_text(json.dumps(event),encoding='utf8')
    except OSError as log_error:
        # Observability must not replace the original COM error or a valid lease.
        import warnings
        warnings.warn(f'Cannot persist Excel borrow diagnostics: {log_error}', RuntimeWarning)


def _acquire_excel_application(win32_client, executable, *, task_excel_host, owned_pid_file, timeout_sec):
    """Recover discovery only, before any workbook mutation. Never replay work."""
    if task_excel_host is not None:
        try:
            app, method = _borrow_task_excel(win32_client, executable, task_excel_host, timeout_sec=timeout_sec)
            return app, method, task_excel_host
        except _TaskExcelUnavailable as exc:
            cleanup = _invalidate_task_excel(task_excel_host)
            if not cleanup['confirmed'] or owned_pid_file is None:
                raise RuntimeError('Task Excel discovery failed; safe replacement cleanup unavailable') from exc
            _record_runtime_timing({'event':'excel_task_host_cold_recovery', 'reason':str(exc),
                                   'cleanup_confirmed':True, 'business_workbook_opened':False})
            # A disconnected old COM server must not be reacquired through a
            # cached ProgID/DispatchEx registration while replacing its owner.
            app, method = _open_excel_application(win32_client, executable,
                owned_pid_file=owned_pid_file, startup_route='explicit')
            return app, method, None
    app, method = _open_excel_application(win32_client, executable, owned_pid_file=owned_pid_file)
    return app, method, None


def _verify_task_excel_idle(app, directory):
    payload = json.loads((Path(directory) / 'ready.json').read_text(encoding='utf8'))
    if int(app.Workbooks.Count) != 1 or not _application_has_bootstrap(app, Path(payload['bootstrap'])):
        raise _PrivateExcelOwnershipError('Task Excel still has a transaction workbook open')


def _task_host_owner(directory, executable, timeout):
    """Reuse existing verified startup, process ownership and host admission."""
    import pythoncom
    import win32com.client
    directory = Path(directory)
    app = None
    pythoncom.CoInitialize()
    try:
        os.environ['DF_PROCESSING_EXCEL_STARTUP_ROUTE'] = 'explicit'
        with _excel_host_lock(timeout_sec=max(1, int(timeout))):
            app, _ = _timed_excel_action('startup', lambda: _open_excel_application(
                win32com.client, Path(executable).resolve(), owned_pid_file=directory / 'owned.json'))
            # Force explicit startup so the task has one persistent ROT anchor.
            binding = json.loads((directory / 'owned.json').read_text(encoding='utf8'))['binding']
            if not binding or not binding.get('bootstrap'):
                raise _PrivateExcelOwnershipError('Task owner requires a private bootstrap')
            settings = {name:getattr(app,name) for name in (
                'Calculation','Iteration','MaxIterations','MaxChange','CalculateBeforeSave',
                'ReferenceStyle','UseSystemSeparators','DecimalSeparator','ThousandsSeparator',
                'DisplayAlerts','EnableEvents','AskToUpdateLinks','AutomationSecurity')}
            pending = directory / 'ready.tmp'
            pending.write_text(json.dumps({'bootstrap':binding['bootstrap'], 'settings':settings}),encoding='utf8')
            pending.replace(directory / 'ready.json')
        parents = _read_owned_pid_file(directory / 'parent.json')
        while not (directory / 'stop').exists() and not (directory / 'invalid').exists():
            if not parents or not _owned_process_still_present(parents[0]):
                break
            pythoncom.PumpWaitingMessages()
            time.sleep(.05)
    finally:
        # Normal shutdown follows borrowers stopping; parent death/poisoned
        # COM permits only exact owned-identity termination, never global kill.
        try:
            if app is not None:
                app.DisplayAlerts = False
                app.Quit()
        finally:
            app = None
            pythoncom.CoUninitialize()
            cleanup = _confirm_owned_cleanup(_read_owned_pid_file(directory / 'owned.json'))
            (directory / 'cleanup.json').write_text(json.dumps(cleanup),encoding='utf8')
    return 0


def find_microsoft_excel(executable: str | Path = "") -> Path | None:
    """Resolve an explicit or conventional Microsoft Excel executable."""

    requested = str(executable or os.getenv("DF_PROCESSING_SDK_EXCEL_EXE", "")).strip()
    if requested and Path(requested).name.casefold() != "excel.exe":
        # This API promises Microsoft Excel semantics. Do not silently label
        # another configured engine as Excel, or silently choose a fallback.
        return None
    candidates = [Path(requested).expanduser()] if requested else []
    if os.name == "nt":
        candidates.extend(
            [
                Path(r"C:\Program Files\Microsoft Office\root\Office16\EXCEL.EXE"),
                Path(r"C:\Program Files (x86)\Microsoft Office\root\Office16\EXCEL.EXE"),
            ]
        )
    for candidate in candidates:
        try:
            resolved = candidate.resolve()
        except OSError:
            continue
        if resolved.is_file():
            return resolved
    return None


def recalculate_workbook_copies(
    paths: Sequence[str | Path],
    *,
    excel_executable: str | Path = "",
    timeout_sec: int = 90,
    queue_timeout_sec: int | None = None,
    calculation_method: str = "automatic",
    task_excel_host: Path | None = None,
) -> dict[str, Any]:
    """Recalculate workbook copies in one queued, private Excel process.

    Excel COM is process-global enough that starting one application per
    concurrent worker is unreliable.  Each caller therefore makes
    one cross-process queue reservation, starts one verified private Excel
    process, and recalculates its complete source/candidate batch there.  The
    queue wait is deliberately separate from the per-workbook calculation
    timeout: concurrency must delay evidence, not turn it into a false failure.
    """

    resolved_paths = [Path(path).resolve() for path in paths]
    if not resolved_paths:
        return {"status": "not_needed", "engine": "microsoft_excel", "processed": 0}
    if len({path.name.casefold() for path in resolved_paths}) != len(resolved_paths):
        raise ValueError("recalculation batch requires unique copy filenames")
    missing = [str(path) for path in resolved_paths if not path.is_file()]
    if missing:
        return {
            "status": "failed",
            "engine": "microsoft_excel",
            "reason": "recalculation_copy_missing",
            "missing": missing[:8],
        }
    executable = find_microsoft_excel(excel_executable)
    if os.name != "nt" or executable is None:
        return {
            "status": "unavailable",
            "engine": "microsoft_excel",
            "reason": "microsoft_excel_not_available",
            "processed": 0,
        }

    method = str(calculation_method or "automatic").strip().casefold()
    if method not in {"automatic", "full", "full_rebuild"}:
        raise ValueError(f"unsupported Excel calculation method: {calculation_method}")
    per_workbook_timeout = max(30, int(timeout_sec))
    queue_timeout = (
        max(30, int(queue_timeout_sec))
        if queue_timeout_sec is not None
        else max(30, int(os.getenv("TABLEFLOW_EXCEL_QUEUE_TIMEOUT_SECONDS", "720")))
    )
    batch = _run_copy_batch_with_recovery(
        resolved_paths,
        executable,
        per_workbook_timeout_sec=per_workbook_timeout,
        queue_timeout_sec=queue_timeout,
        calculation_method=method,
        **({'task_excel_host':task_excel_host} if task_excel_host is not None else {}),
    )
    raw_items = [item for item in batch.get("items") or [] if isinstance(item, dict)]
    items_by_name = {str(item.get("file") or "").casefold(): item for item in raw_items}
    batch_failure = next((item for item in batch.get("failures") or []
                          if isinstance(item, dict) and not item.get("file")), {})
    items: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    processed = 0
    for path in resolved_paths:
        item = dict(items_by_name.get(path.name.casefold()) or {})
        item.setdefault("file", path.name)
        if (not item.get("ok") or batch.get("cleanup", {}).get("confirmed") is False or batch_failure
                or (task_excel_host is not None and not batch.get('ok'))):
            # Killing an invalid shared application is cleanup proof, NOT
            # successful release/calculation proof. A saved item cannot lend
            # success to a borrower whose final transaction barrier failed.
            item["ok"] = False
            item.setdefault("error", str(batch.get("error") or batch_failure.get("error") or "Excel recalculation failed"))
            failures.append(
                {
                    "file": path.name,
                    "error": str(item.get("error") or "Excel recalculation failed"),
                    "stage": item.get("stage") or batch_failure.get("stage") or "unknown",
                    "worker_returncode": batch.get("worker_returncode"),
                    "terminated_owned_excel_pids": list(
                        batch.get("terminated_owned_excel_pids") or []
                    ),
                }
            )
        else:
            processed += 1
        items.append(item)
    return {
        "status": "available" if not failures else "failed",
        "engine": "microsoft_excel",
        "processed": processed,
        "startup_method": str(batch.get("startup_method") or ""),
        "engine_identity": batch.get("engine_identity"),
        "calculation_method": method,
        "queue_wait_seconds": batch.get("queue_wait_seconds"),
        "failures": failures[:8],
        "lifecycle_failures": batch.get("failures", []),
        "items": items,
        "isolation": "one_queued_owned_excel_process_per_caller_batch",
        "com_retry_count": batch.get("com_retry_count", 0),
        "com_retry_events": batch.get("com_retry_events", []),
        "cleanup": batch.get("cleanup", {}),
        "last_stage": batch.get("last_stage"),
        "stage_timings": batch.get("stage_timings", []),
        **({'copy_recovery_events':batch['copy_recovery_events']} if batch.get('copy_recovery_events') else {}),
        **({'copy_recovery_attempts':batch['copy_recovery_attempts']} if batch.get('copy_recovery_attempts') else {}),
    }


def _run_copy_batch_with_recovery(paths, executable, *, per_workbook_timeout_sec,
                                 queue_timeout_sec, calculation_method, task_excel_host=None):
    """At most one fresh-process retry of a proven, disposable-copy failure.

    Never retry user code, native mutation requests, uncertain cleanup or a
    generic Open/format error. Restore pre-attempt bytes before retrying: a
    failed Save may already have changed caches. Iteration/precision/date
    settings and the original calculation deadline remain authoritative.
    """
    with tempfile.TemporaryDirectory(prefix='tf-xl-recovery-') as directory:
        backups = {}
        for index, path in enumerate(paths):
            backup = Path(directory) / (str(index) + path.suffix)
            shutil.copy2(path, backup); backups[path.name.casefold()] = backup
        started = time.monotonic()
        batch = _run_recalculation_batch_worker(paths, executable,
            per_workbook_timeout_sec=per_workbook_timeout_sec, queue_timeout_sec=queue_timeout_sec,
            calculation_method=calculation_method, **({'task_excel_host':task_excel_host} if task_excel_host is not None else {}))
        elapsed = max(0., time.monotonic() - started - float(batch.get('queue_wait_seconds') or 0))
        if batch.get('cleanup', {}).get('confirmed') is not True:
            return batch
        initial_report = copy.deepcopy(batch)
        items = {str(item.get('file', '')).casefold():dict(item) for item in batch.get('items', [])}
        global_failures = [f for f in batch.get('failures', []) if not f.get('file')]
        if global_failures:
            # A COM release error is recoverable only after the identified old
            # process actually exited, not merely after a borrower released a
            # lease. Unknown lifecycle errors retain the strict failure path.
            if (batch.get('owned_process_exit_confirmed') is not True or not all(
                    f.get('stage') in {'quit', 'task_host_release'}
                    and f.get('recovery_kind') == 'transient_excel_com'
                    for f in global_failures)):
                return batch
            # Nothing from the failed release is promoted as successful. Even
            # saved items need fresh validation from their pre-attempt copies.
            for item in items.values():
                if item.get('ok'):
                    item.update(ok=False, recovery_kind='transient_excel_com',
                        error='Batch COM release failed; saved copy requires fresh validation')
        events = []
        attempts = [{'attempt': 0, 'report': initial_report}]
        for path in paths:
            key = path.name.casefold(); item = items.get(key, {'file':path.name, 'ok':False})
            kind = item.get('recovery_kind')
            if item.get('ok') or kind not in {'automatic_calculation_never_started', 'transient_excel_com', 'iteration_setter_refused'}:
                continue
            used = float(item.get('elapsed_seconds', elapsed))
            remaining = int(per_workbook_timeout_sec - used)
            if remaining < 30:
                continue  # Never manufacture a fresh full timeout allowance.
            method = 'full_rebuild' if kind == 'automatic_calculation_never_started' else calculation_method
            restored = False
            try:
                shutil.copy2(backups[key], path)
                restored = True
                retry = _run_recalculation_batch_worker([path], executable,
                    per_workbook_timeout_sec=remaining, queue_timeout_sec=queue_timeout_sec,
                    calculation_method=method)  # No poisoned task host is reused.
            except Exception as exc:
                # Preserve recovery/restore failures too; absence of a worker
                # report is not proof that a newly launched process exited.
                retry = {'ok':False, 'items':[], 'last_stage':'retry_worker' if restored else 'restore_copy',
                    'error':f'{type(exc).__name__}: {exc}',
                    'cleanup':{'confirmed':not restored}, 'exception_type':type(exc).__name__}
            attempts.append({'attempt':1, 'file':path.name, 'report':copy.deepcopy(retry)})
            replacement = next((dict(x) for x in retry.get('items', []) if x.get('file') == path.name),
                {'file':path.name, 'ok':False, 'stage':retry.get('last_stage', 'unknown'),
                 'error':retry.get('error', 'Fresh Excel recovery returned no item')})
            if not retry.get('ok') or retry.get('cleanup', {}).get('confirmed') is not True:
                replacement['ok'] = False
                failure = next((f for f in retry.get('failures', []) if f.get('error')), {})
                replacement.setdefault('error', failure.get('error') or retry.get('error') or 'Fresh Excel recovery/cleanup failed')
                replacement.setdefault('stage', failure.get('stage') or retry.get('last_stage', 'unknown'))
            event = {'file':path.name, 'reason':kind, 'original_failure':item,
                'retry_method':method, 'remaining_calculation_timeout_seconds':remaining,
                'restored_original_copy':restored, 'fresh_process_requested':restored,
                'fresh_process':bool(retry.get('engine_identity') and retry.get('startup_method')),
                'startup_method':retry.get('startup_method'), 'engine_identity':retry.get('engine_identity'),
                'cleanup':retry.get('cleanup'), 'retry_ok':bool(replacement.get('ok'))}
            events.append(event); items[key] = replacement
            batch['queue_wait_seconds'] = float(batch.get('queue_wait_seconds') or 0) + float(retry.get('queue_wait_seconds') or 0)
            batch['stage_timings'] = list(batch.get('stage_timings', [])) + list(retry.get('stage_timings', []))
            batch['com_retry_count'] = int(batch.get('com_retry_count') or 0) + int(retry.get('com_retry_count') or 0)
            batch['com_retry_events'] = list(batch.get('com_retry_events', [])) + list(retry.get('com_retry_events', []))
            if retry.get('cleanup', {}).get('confirmed') is not True:
                batch['cleanup'] = retry.get('cleanup', {'confirmed':False}); break
        if events or global_failures:
            result_items = [items.get(path.name.casefold(), {'file':path.name, 'ok':False,
                'error':'No calculation result'}) for path in paths]
            batch.update(items=result_items, processed=sum(bool(x.get('ok')) for x in result_items),
                failures=([x for x in result_items if not x.get('ok')]
                          + (global_failures if not all(x.get('ok') for x in result_items) else [])),
                copy_recovery_events=events, copy_recovery_attempts=attempts,
                ok=all(x.get('ok') for x in result_items) and batch.get('cleanup', {}).get('confirmed') is True)
        return batch


def _run_recalculation_worker(
    path: Path,
    executable: Path,
    *,
    timeout_sec: int,
) -> dict[str, Any]:
    """Backward-compatible single-workbook wrapper used by focused tests."""

    return _run_recalculation_batch_worker(
        [path],
        executable,
        per_workbook_timeout_sec=max(30, int(timeout_sec)),
        queue_timeout_sec=max(30, int(timeout_sec)),
        calculation_method="automatic",
    )


def _run_recalculation_batch_worker(
    paths: Sequence[Path],
    executable: Path,
    *,
    per_workbook_timeout_sec: int,
    queue_timeout_sec: int,
    calculation_method: str,
    structure_plan: dict[str, list[dict[str, Any]]] | None = None,
    task_excel_host: Path | None = None,
) -> dict[str, Any]:
    resolved_paths = [Path(path).resolve() for path in paths]
    # Cleanup failures must not replace calculation results. The directory has
    # no input files, only ownership/progress diagnostics.
    temporary = tempfile.TemporaryDirectory(prefix="tf-xl-", ignore_cleanup_errors=True)
    with temporary:
        owned_pid_file = Path(temporary.name) / "owned-pids.json"
        state_path = Path(temporary.name) / "progress.json"
        command = [
            sys.executable, str(Path(__file__).resolve()), "--worker",
            "--excel-exe", str(executable), "--calculation-timeout-sec",
            str(max(15, int(per_workbook_timeout_sec))),
            "--calculation-method", calculation_method,
            "--owned-excel-pid-file", str(owned_pid_file),
            "--state-path", str(state_path),
            *[str(path) for path in resolved_paths],
        ]
        if structure_plan:
            plan_path = Path(temporary.name) / "structure.json"
            plan_path.write_text(json.dumps(structure_plan), encoding="utf-8")
            command.extend(["--structure-plan", str(plan_path)])
        if task_excel_host is not None:
            command.extend(['--task-excel-host', str(task_excel_host)])
        queue_started = time.monotonic()
        try:
            with _excel_host_lock(timeout_sec=max(30, int(queue_timeout_sec))):
                queue_wait_seconds = round(time.monotonic() - queue_started, 3)
                timed_out = False
                try:
                    completed = subprocess.run(
                        command, text=True, encoding="utf-8", errors="replace",
                        capture_output=True,
                        env={**os.environ, 'PYTHONUTF8':'1', 'PYTHONIOENCODING':'utf-8'},
                        timeout=max(30, int(per_workbook_timeout_sec)) * max(1, len(resolved_paths)) + 45,
                        creationflags=int(getattr(subprocess, "CREATE_NO_WINDOW", 0)),
                        check=False,
                    )
                except subprocess.TimeoutExpired:
                    timed_out = True
                    completed = None
                except BaseException:
                    # Any launch/interruption failure still owns its cleanup.
                    _confirm_owned_cleanup(_read_owned_pid_file(owned_pid_file))
                    if task_excel_host is not None:
                        _invalidate_task_excel(task_excel_host)
                    raise
                payload: dict[str, Any] = {}
                if completed is not None:
                    for line in reversed((completed.stdout or "").splitlines()):
                        try:
                            candidate = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        if isinstance(candidate, dict):
                            payload = candidate
                            break
                if not payload and state_path.is_file():
                    try:
                        payload = json.loads(state_path.read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        payload = {}
                # Still inside the reservation: never release a live owned COM
                # process and allow a second worker to collide with it.
                cleanup = _confirm_owned_cleanup(_read_owned_pid_file(owned_pid_file))
                if task_excel_host is not None and (timed_out or completed is None or completed.returncode != 0 or not payload.get('ok')):
                    cleanup = _invalidate_task_excel(task_excel_host)
                payload["cleanup"] = cleanup
                if timed_out:
                    payload.update(ok=False, error="excel_recalculation_timeout")
                    completed_items = {str(item.get("file")): item for item in payload.get("items", [])}
                    payload["items"] = [
                        completed_items.get(path.name, {
                            "file": path.name, "ok": False,
                            "error": "excel_recalculation_timeout",
                            "stage": payload.get("last_stage", "unknown"),
                        }) for path in resolved_paths
                    ]
                return {
                    **payload,
                    "ok": bool(completed is not None and completed.returncode == 0 and payload.get("ok") and cleanup["confirmed"]),
                    "worker_returncode": completed.returncode if completed else None,
                    "stderr_tail": (completed.stderr or "")[-1200:] if completed else "",
                    "queue_wait_seconds": queue_wait_seconds,
                }
        except TimeoutError as exc:
            return {
                "ok": False, "error": f"excel_recalculation_lock_timeout:{exc}",
                "items": [{"file": path.name, "ok": False, "stage": "queue",
                           "error": "excel_queue_timeout"} for path in resolved_paths],
                "queue_wait_seconds": round(time.monotonic() - queue_started, 3),
            }


def inspect_recalculated_formula_values(
    formula_workbook_path: str | Path,
    recalculated_workbook_path: str | Path,
    *,
    focus_cells: Sequence[str] = (),
    focus_ranges: Sequence[str] = (),
    focus_sheets: Sequence[str] = (),
    max_scanned_cells: int = 250_000,
    max_formula_cells: int = 100_000,
    max_reported_values: int = 80,
) -> dict[str, Any]:
    """Read formula caches after Excel recalculation without inferring semantics."""

    formula_book = load_workbook(
        Path(formula_workbook_path),
        data_only=False,
        read_only=True,
        keep_links=False,
    )
    value_book = load_workbook(
        Path(recalculated_workbook_path),
        data_only=True,
        read_only=False,
        keep_links=False,
    )
    focus = {str(cell).casefold() for cell in focus_cells if "!" in str(cell)}
    parsed_focus_ranges: list[tuple[str, int, int, int, int]] = []
    for raw_range in focus_ranges:
        text = str(raw_range or "").strip()
        if "!" not in text:
            continue
        sheet, address = text.rsplit("!", 1)
        sheet = sheet.strip().strip("'").replace("''", "'")
        try:
            min_col, min_row, max_col, max_row = range_boundaries(address.replace("$", ""))
        except (TypeError, ValueError):
            continue
        parsed_focus_ranges.append((sheet.casefold(), min_row, min_col, max_row, max_col))
    focus_sheet_set = {
        str(sheet).strip().strip("'").replace("''", "'").casefold()
        for sheet in focus_sheets
        if str(sheet).strip()
    }
    focus_requested = bool(focus or parsed_focus_ranges or focus_sheet_set)
    errors: list[str] = []
    values: list[dict[str, Any]] = []
    formula_count = 0
    scanned = 0
    truncated = False
    try:
        for formula_sheet in formula_book.worksheets:
            if formula_sheet.title not in value_book.sheetnames:
                continue
            value_sheet = value_book[formula_sheet.title]
            for row in formula_sheet.iter_rows():
                for cell in row:
                    scanned += 1
                    if scanned > max(1, int(max_scanned_cells)):
                        truncated = True
                        break
                    formula = cell.value
                    if not (isinstance(formula, str) and formula.startswith("=")):
                        continue
                    formula_count += 1
                    if formula_count > max(1, int(max_formula_cells)):
                        truncated = True
                        break
                    cell_id = f"{formula_sheet.title}!{cell.coordinate}"
                    calculated = value_sheet[cell.coordinate].value
                    upper = calculated.upper() if isinstance(calculated, str) else ""
                    if any(marker in upper for marker in _FORMULA_ERROR_MARKERS):
                        errors.append(cell_id)
                    # A focused request remains the precise path.  For a
                    # same-session close with no explicit focus, retain a
                    # bounded prefix of formula results so the host receipt
                    # contains useful facts rather than only an error count.
                    in_focus_range = any(
                        sheet_name == formula_sheet.title.casefold()
                        and min_row <= cell.row <= max_row
                        and min_col <= cell.column <= max_col
                        for sheet_name, min_row, min_col, max_row, max_col in parsed_focus_ranges
                    )
                    in_focus_sheet = formula_sheet.title.casefold() in focus_sheet_set
                    if (
                        (not focus_requested or cell_id.casefold() in focus or in_focus_range or in_focus_sheet)
                        and len(values) < max_reported_values
                    ):
                        values.append(
                            {
                                "cell": cell_id,
                                "formula": formula,
                                "calculated_value": _json_value(calculated),
                            }
                        )
                if truncated:
                    break
            if truncated:
                break
    finally:
        formula_book.close()
        value_book.close()
    return {
        "formula_cell_count": formula_count,
        "scanned_cell_count": scanned,
        "scan_truncated": truncated,
        "formula_error_cells": errors[:200],
        "error_cells_truncated": len(errors) > 200,
        "calculated_values": values,
    }


def _json_value(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


@contextlib.contextmanager
def _excel_host_lock(*, timeout_sec: int) -> Iterator[None]:
    """Serialize Excel automation across runtime worker processes on Windows."""

    if os.name != "nt":
        yield
        return
    import msvcrt

    lock_path = _excel_lock_path()
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = lock_path.open("a+b")
    if handle.tell() == 0:
        handle.write(b"0")
        handle.flush()
    deadline = time.monotonic() + max(1, int(timeout_sec))
    acquired = False
    wait_started = time.monotonic()
    acquired_at = None
    try:
        while time.monotonic() < deadline:
            try:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                acquired = True
                acquired_at = time.monotonic()
                _record_runtime_timing({"event": "excel_acquired", "queue_seconds": acquired_at - wait_started})
                break
            except OSError:
                time.sleep(0.1)
        if not acquired:
            raise TimeoutError(str(lock_path))
        quarantine = lock_path.with_suffix(".quarantine.json")
        if quarantine.exists():
            if not _wait_for_owned_excel_exit(_read_owned_pid_file(quarantine), timeout_sec=1):
                raise TimeoutError("excel_owned_cleanup_pending")
            quarantine.unlink(missing_ok=True)
        yield
    finally:
        if acquired:
            try:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
        handle.close()
        finished = time.monotonic()
        _record_runtime_timing({
            "event": "excel_reservation", "acquired": acquired,
            "queue_seconds": (acquired_at or finished) - wait_started,
            "held_seconds": finished - acquired_at if acquired_at is not None else 0.0,
        })


def _excel_lock_path() -> Path:
    """One user/host resource domain, independent of per-task TEMP directories."""
    root = os.getenv("TABLEFLOW_EXCEL_LOCK_DIR", "").strip()
    if root:
        return Path(root).expanduser().resolve() / "excel.lock"
    base = Path(os.getenv("LOCALAPPDATA") or Path.home())
    return base / "TableFlow" / "locks" / "excel.lock"


class ExcelHostPreflightError(RuntimeError):
    """Host configuration failed before any generated script/provider call."""

    def __init__(self, evidence: dict[str, Any]):
        super().__init__("Excel host cannot access its shared lock; repair host permissions before resuming")
        self.control_event = {
            "decision": "fail_harness", "origin": "harness", "model_actionable": False,
            "code": "excel_host_preflight_failed", "stage": "host_preflight",
            "safe_to_retry": True, "effects": {"request": "none", "session": "none", "script": "not_started"},
            "cause_evidence": evidence,
        }


def preflight_excel_host(executable: str | Path = "") -> dict[str, Any]:
    """Check host permissions without launching Excel or waiting for a lease.

    The generated program still runs in its existing restricted environment.
    Do not relocate the lock to a per-task directory: all workers and scorers
    must contend in the SAME host resource domain. This is not an acquire test.
    """
    binary = find_microsoft_excel(executable)
    if os.name != "nt" or binary is None:
        return {"status": "not_available", "excel_started": False}
    path = _excel_lock_path()
    probe = path.parent / (".permission-" + uuid.uuid4().hex)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a+b"):
            pass
        # Atomic publication/removal is required for ownership quarantine too.
        probe.write_bytes(b"host-permission-check")
        probe.unlink()
    except OSError as exc:
        raise ExcelHostPreflightError({"exception_type": type(exc).__name__,
            "errno": exc.errno, "winerror": getattr(exc, "winerror", None),
            "lock_path": str(path), "excel_started": False}) from exc
    return {"status": "ready", "excel_executable": str(binary),
            "lock_path": str(path), "excel_started": False}


def _registered_excel_server() -> str:
    """Read effective COM registration; never repair registry or file associations."""
    if os.name != "nt":
        return ""
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, r"Excel.Application\CLSID") as key:
            clsid = str(winreg.QueryValueEx(key, None)[0])
        with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, rf"CLSID\{clsid}\LocalServer32") as key:
            # ServerExecutable is authoritative when provided. Otherwise read
            # the standard command, not MSI's named multi-string descriptor.
            try:
                value = winreg.QueryValueEx(key, "ServerExecutable")[0]
            except OSError:
                value = winreg.QueryValueEx(key, None)[0]
        if not isinstance(value, str):
            return ""
        match = re.match(r'^\s*"?(.+?\.exe)(?:"|\s|$)', os.path.expandvars(value), re.I)
        return match.group(1) if match else ""
    except OSError:
        return ""


def _confirm_owned_cleanup(pids: Sequence[int]) -> dict[str, Any]:
    terminated = _terminate_owned_excel_processes(pids)
    confirmed = _wait_for_owned_excel_exit(pids, timeout_sec=5)
    if not confirmed:
        _quarantine_owned_excel(pids)
    return {"confirmed": confirmed, "terminated_owned_excel_pids": terminated}


def _quarantine_owned_excel(pids: Sequence[int]) -> None:
    if not pids:
        return
    path = _excel_lock_path().with_suffix(".quarantine.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    _write_owned_pid_file(path, pids)


def _record_runtime_timing(event: dict[str, Any]) -> None:
    """Private diagnostic sidecar; never exposed to generated code or the LLM."""
    directory = os.getenv("DF_PROCESSING_RUNTIME_TIMING_DIR", "")
    if not directory:
        return
    try:
        root = Path(directory)
        root.mkdir(parents=True, exist_ok=True)
        with (root / f"{os.getpid()}.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"pid": os.getpid(), "at_ns": time.time_ns(), **event}) + "\n")
    except OSError:
        # An observation sink cannot invalidate an otherwise valid workbook.
        pass


def _excel_process_id(application: Any) -> int:
    hwnd = int(application.Hwnd)
    pid = ctypes.c_ulong(0)
    ctypes.windll.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    if not pid.value:
        raise RuntimeError("Excel COM application did not expose an owning PID")
    return int(pid.value)


def _register_product_job(pid: int) -> None:
    """Attach an already-proven private Excel PID to its product run's job.

    COM servers are not necessarily child processes. Without explicit job
    membership, killing the router's process tree can leave Excel running.
    Historical/standalone runs have no job name and remain unchanged.
    """
    job_name = os.environ.get("DF_PRODUCT_PROCESS_JOB_NAME", "")
    if not job_name or os.name != "nt":
        return
    import win32api
    import win32con
    import win32job
    job = win32job.OpenJobObject(win32job.JOB_OBJECT_ALL_ACCESS, False, job_name)
    process = None
    try:
        process = win32api.OpenProcess(
            win32con.PROCESS_SET_QUOTA | win32con.PROCESS_TERMINATE
            | win32con.PROCESS_QUERY_INFORMATION, False, int(pid)
        )
        if not win32job.IsProcessInJob(process, job):
            win32job.AssignProcessToJobObject(job, process)
    finally:
        if process is not None:
            process.Close()
        job.Close()


class _OwnedPID(int):
    """PID plus immutable OS identity. An integer alone is not kill authority."""
    def __new__(cls, pid, created, image):
        obj = int.__new__(cls, pid)
        obj.created = int(created)
        obj.image = str(image)
        return obj


@contextlib.contextmanager
def _process_handle(pid: int, *, terminate=False):
    from ctypes import wintypes
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    handle = kernel.OpenProcess(0x1000 | 0x100000 | (0x0001 if terminate else 0), False, int(pid))
    if not handle:
        error = ctypes.get_last_error()
        if error == 87:  # PID no longer exists.
            yield None, kernel
            return
        raise ctypes.WinError(error)
    try:
        yield handle, kernel
    finally:
        kernel.CloseHandle(handle)


def _identity_from_handle(pid, handle, kernel):
    from ctypes import wintypes
    kernel.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    kernel.GetProcessTimes.restype = wintypes.BOOL
    created, exited, system, user = (wintypes.FILETIME() for _ in range(4))
    if not kernel.GetProcessTimes(handle, ctypes.byref(created), ctypes.byref(exited), ctypes.byref(system), ctypes.byref(user)):
        raise ctypes.WinError(ctypes.get_last_error())
    kernel.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
    kernel.QueryFullProcessImageNameW.restype = wintypes.BOOL
    buffer = ctypes.create_unicode_buffer(32768)
    length = wintypes.DWORD(len(buffer))
    if not kernel.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(length)):
        raise ctypes.WinError(ctypes.get_last_error())
    return _OwnedPID(pid, (created.dwHighDateTime << 32) | created.dwLowDateTime,
                     str(Path(buffer.value).resolve()))


def _capture_owned_pid(pid):
    with _process_handle(pid) as (handle, kernel):
        if handle is None or _handle_has_exited(handle, kernel):
            raise ProcessLookupError(f'Excel process {pid} exited before ownership was verified')
        return _identity_from_handle(pid, handle, kernel)


def _handle_has_exited(handle, kernel):
    from ctypes import wintypes
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    result = kernel.WaitForSingleObject(handle, 0)
    if result == 0xFFFFFFFF:
        raise ctypes.WinError(ctypes.get_last_error())
    return result == 0


def _same_identity(expected, actual):
    return (isinstance(expected, _OwnedPID) and isinstance(actual, _OwnedPID)
            and int(expected) == int(actual) and expected.created == actual.created
            and ntpath.normcase(expected.image) == ntpath.normcase(actual.image))


def _hide_owned_excel_frames(pid, handle, kernel, win32gui, win32process):
    """Presentation only; no COM calls or clicks, and only this OS identity."""
    from ctypes import wintypes
    show = ctypes.windll.user32.ShowWindowAsync
    show.argtypes = [wintypes.HWND, ctypes.c_int]
    show.restype = wintypes.BOOL
    hidden = 0
    def visit(hwnd, _):
        nonlocal hidden
        try:
            if _handle_has_exited(handle, kernel):
                return
            if win32process.GetWindowThreadProcessId(hwnd)[1] != int(pid):
                return
            if win32gui.IsWindowVisible(hwnd):
                # Dialogs belong to the same verified automation process too.
                # Hide, never click/accept them: an unresolved modal dialog is
                # still subject to the existing owned-process watchdog.
                _record_runtime_timing({"event": "excel_owned_window_hidden",
                    "owner_pid": int(pid), "window_class": win32gui.GetClassName(hwnd)})
                # Async avoids blocking the guardian on a busy GUI thread.
                show(hwnd, 0)
                hidden += 1
        except Exception:
            return
    win32gui.EnumWindows(visit, None)
    return hidden


def _start_owned_window_guard(pid):
    """Hide reappearing owned Excel frames until that exact process exits.

    Excel can re-show its GUI during Open, before a COM Visible=False call can
    return. This small OS-only guardian neither binds COM nor dismisses dialogs.
    It is bounded by the same process lifecycle/watchdog as the Excel worker.
    """
    if os.name != 'nt' or not isinstance(pid, _OwnedPID):
        return
    def guard():
        hidden = 0
        try:
            import win32gui
            import win32process
            with _process_handle(pid) as (handle, kernel):
                if handle is None or not _same_identity(pid, _identity_from_handle(pid, handle, kernel)):
                    return
                while not _handle_has_exited(handle, kernel):
                    hidden += _hide_owned_excel_frames(pid, handle, kernel, win32gui, win32process)
                    time.sleep(.02)
        except Exception as exc:
            _record_runtime_timing({'event': 'excel_window_guard_error', 'owned_pid': int(pid),
                                   'error': f'{type(exc).__name__}: {exc}'})
        finally:
            _record_runtime_timing({'event': 'excel_window_guard_exit', 'owned_pid': int(pid),
                                   'hide_requests': hidden})
    threading.Thread(target=guard, name=f'excel-visibility-{int(pid)}', daemon=True).start()


def _write_owned_pid_file(path: Path | None, pids: Sequence[int], *, binding=None) -> None:
    if path is None:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    identities = {str(int(pid)): {"created": pid.created, "image": pid.image}
                  for pid in pids if isinstance(pid, _OwnedPID)}
    temporary.write_text(
        json.dumps({"schema": "tableflow.owned-excel.v2", "pids": sorted({int(pid) for pid in pids if int(pid) > 0}),
                    "identities": identities, "binding": binding}),
        encoding="utf-8",
    )
    temporary.replace(path)


def _read_owned_pid_file(path: Path | None) -> list[int]:
    if path is None or not path.is_file():
        return []
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    result = []
    for value in payload.get("pids") or []:
        if not str(value).isdigit() or int(value) <= 0:
            continue
        identity = (payload.get('identities') or {}).get(str(value)) or {}
        if isinstance(identity.get('created'), int) and identity.get('image'):
            result.append(_OwnedPID(int(value), identity['created'], identity['image']))
        else:
            result.append(int(value))  # Legacy: observe only, never kill by PID alone.
    return result


def _process_image_name(pid: int) -> str:
    if os.name != "nt" or pid <= 0:
        return ""
    completed = subprocess.run(  # noqa: S603
        ["tasklist.exe", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        check=False,
        creationflags=int(getattr(subprocess, "CREATE_NO_WINDOW", 0)),
    )
    output = (completed.stdout or "").strip()
    if not output or output.upper().startswith("INFO:"):
        return ""
    try:
        row = next(csv.reader([output]))
    except (csv.Error, StopIteration):
        return ""
    return str(row[0]).strip() if row else ""


def _excel_process_ids() -> set[int]:
    """Return existing Excel/WPS spreadsheet PIDs without claiming ownership."""

    if os.name != "nt":
        return set()
    pids: set[int] = set()
    for image in sorted(_SPREADSHEET_AUTOMATION_IMAGES):
        completed = subprocess.run(  # noqa: S603
            ["tasklist.exe", "/FI", f"IMAGENAME eq {image}", "/FO", "CSV", "/NH"],
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            check=False,
            creationflags=int(getattr(subprocess, "CREATE_NO_WINDOW", 0)),
        )
        for raw_line in (completed.stdout or "").splitlines():
            line = raw_line.strip()
            if not line or line.upper().startswith("INFO:"):
                continue
            try:
                row = next(csv.reader([line]))
            except (csv.Error, StopIteration):
                continue
            if (
                len(row) < 2
                or str(row[0]).strip().casefold()
                not in _SPREADSHEET_AUTOMATION_IMAGES
            ):
                continue
            raw_pid = str(row[1]).replace(",", "").strip()
            if raw_pid.isdigit() and int(raw_pid) > 0:
                pids.add(int(raw_pid))
    return pids


def _wait_for_owned_excel_exit(
    pids: Sequence[int],
    *,
    timeout_sec: float = 20.0,
) -> bool:
    if os.name != "nt" or not pids:
        return True
    deadline = time.monotonic() + max(1.0, timeout_sec)
    while time.monotonic() < deadline:
        if not any(_owned_process_still_present(pid) for pid in pids):
            return True
        time.sleep(0.25)
    return False


def _owned_process_still_present(pid):
    try:
        actual = _capture_owned_pid(int(pid))
    except ProcessLookupError:
        return False
    except OSError:
        return True  # Inaccessible is not proof of exit.
    if not isinstance(pid, _OwnedPID):
        return True  # An old PID-only record cannot prove which process it was.
    return _same_identity(pid, actual)


def _terminate_owned_excel_processes(pids: Sequence[int]) -> list[int]:
    terminated: list[int] = []
    if os.name != "nt":
        return terminated
    from ctypes import wintypes
    for pid in {int(value): value for value in pids if int(value) > 0}.values():
        if not isinstance(pid, _OwnedPID) or Path(pid.image).name.casefold() not in _SPREADSHEET_AUTOMATION_IMAGES:
            continue
        try:
            # Validate and terminate through the SAME handle, so PID reuse
            # between a name check and taskkill cannot target someone else.
            with _process_handle(pid, terminate=True) as (handle, kernel):
                if handle is None or _handle_has_exited(handle, kernel) or not _same_identity(pid, _identity_from_handle(pid, handle, kernel)):
                    continue
                kernel.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
                kernel.TerminateProcess.restype = wintypes.BOOL
                if kernel.TerminateProcess(handle, 1):
                    terminated.append(int(pid))
        except OSError:
            continue
    return terminated


def _workbook_requests_iteration(path: Path) -> bool:
    return bool(_workbook_calculation_settings(path).get("iteration_enabled"))


def _workbook_calculation_settings(path: Path) -> dict[str, Any]:
    with zipfile.ZipFile(path) as archive:
        root = ET.fromstring(archive.read("xl/workbook.xml"))
    node = root.find("{http://schemas.openxmlformats.org/spreadsheetml/2006/main}calcPr")
    if node is None:
        return {"status": "default", "iteration_enabled": False}
    settings: dict[str, Any] = {"status": "explicit", "iteration_enabled": node.get("iterate", "0").lower() in {"true", "1"}}
    if node.get("iterateCount") is not None:
        settings["iteration_count"] = int(node.get("iterateCount"))
    if node.get("iterateDelta") is not None:
        settings["iteration_delta"] = float(node.get("iterateDelta"))
    return settings


def _apply_workbook_iteration_settings(application: Any, path: Path, retry_call=None) -> dict[str, Any]:
    """Bind application-scoped iteration settings to this workbook, even off mode.

    This does not calculate, select an answer, or change precision/date systems.
    Missing attributes use OOXML defaults, never the preceding workbook's state.
    """
    settings = _workbook_calculation_settings(path)
    call = retry_call or _retry_excel_call
    for name, value, stage in (
        ('Iteration', settings['iteration_enabled'], 'iteration'),
        ('MaxIterations', settings.get('iteration_count', 100), 'iteration_count'),
        ('MaxChange', settings.get('iteration_delta', 0.001), 'iteration_delta')):
        if call(lambda: getattr(application, name, None), stage=stage + '_read') != value:
            call(lambda: setattr(application, name, value), stage=stage)
    return settings


def _clear_recalculation_scheduler_flags(path: Path) -> None:
    temporary = path.with_suffix(path.suffix + ".recalc.tmp")
    try:
        with zipfile.ZipFile(path, "r") as source, zipfile.ZipFile(
            temporary, "w"
        ) as target:
            for info in source.infolist():
                data = source.read(info.filename)
                if info.filename == "xl/workbook.xml":
                    data = re.sub(
                        rb'\s+(?:fullCalcOnLoad|forceFullCalc)="[^"]*"',
                        b"",
                        data,
                    )
                target.writestr(info, data)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _find_running_excel_application(
    win32_client: Any,
    executable: Path,
    *,
    eligible_pids: set[int],
    bootstrap_path: Path | None = None,
    diagnostics: list | None = None,
) -> Any | None:
    """Find Microsoft Excel through the ROT without resolving a hijacked ProgID.

    WPS can register ``Excel.Application`` system-wide.  Enumerating running
    objects and wrapping the object directly lets us select the application by
    executable path, the exact launched PID and private bootstrap moniker,
    without changing the user's file associations.
    """

    if not eligible_pids or bootstrap_path is None:
        return None
    try:
        import pythoncom  # type: ignore[import-untyped]

        running = pythoncom.GetRunningObjectTable()
        bind_context = pythoncom.CreateBindCtx(0)
        enumeration = running.EnumRunning()
    except Exception as exc:
        _lookup_diagnostic(diagnostics, 'rot_initialization', exc)
        return None
    while True:
        try:
            monikers = enumeration.Next(1)
        except Exception as exc:
            _lookup_diagnostic(diagnostics, 'rot_enumeration', exc)
            return None
        if not monikers:
            return None
        moniker = monikers[0]
        try:
            # Do not GetObject on unrelated Excel instances (a busy user's COM
            # server can block before we ever reach its PID check).
            display_name = moniker.GetDisplayName(bind_context, None)
            if ntpath.normcase(ntpath.normpath(str(display_name))) != ntpath.normcase(str(bootstrap_path.resolve())):
                continue
            running_object = running.GetObject(moniker)
            dispatched = win32_client.Dispatch(running_object)
            application = getattr(dispatched, "Application", dispatched)
            if _excel_process_id(application) not in eligible_pids:
                continue
            if Path(str(application.Path)).resolve() != executable.parent:
                continue
            return application
        except Exception as exc:
            _lookup_diagnostic(diagnostics, 'rot_candidate', exc)
            continue


def _find_excel_application_by_window(
    win32_client: Any,
    executable: Path,
    *,
    eligible_pids: set[int],
    diagnostics: list | None = None,
) -> Any | None:
    """Bind Excel's native object model through an eligible process window."""

    if not eligible_pids:
        return None
    try:
        import pythoncom  # type: ignore[import-untyped]
        import win32con  # type: ignore[import-untyped]
        import win32gui  # type: ignore[import-untyped]
        import win32process  # type: ignore[import-untyped]
    except ImportError as exc:
        _lookup_diagnostic(diagnostics, 'window_import', exc)
        return None

    top_windows: list[int] = []

    def collect_top(hwnd: int, _context: Any) -> None:
        try:
            _thread, pid = win32process.GetWindowThreadProcessId(hwnd)
            if int(pid) in eligible_pids:
                top_windows.append(int(hwnd))
        except Exception as exc:
            _lookup_diagnostic(diagnostics, 'window_pid_lookup', exc)
            return

    try:
        win32gui.EnumWindows(collect_top, None)
    except Exception as exc:
        _lookup_diagnostic(diagnostics, 'window_enumeration', exc)
        return None
    for top in top_windows:
        native_windows: list[int] = []

        def collect_child(hwnd: int, _context: Any) -> None:
            try:
                if str(win32gui.GetClassName(hwnd)).casefold() == "excel7":
                    native_windows.append(int(hwnd))
            except Exception as exc:
                _lookup_diagnostic(diagnostics, 'child_window_class', exc)
                return

        try:
            win32gui.EnumChildWindows(top, collect_child, None)
        except Exception as exc:
            _lookup_diagnostic(diagnostics, 'child_window_enumeration', exc)
            continue
        for hwnd in native_windows:
            try:
                response = win32gui.SendMessageTimeout(
                    hwnd,
                    win32con.WM_GETOBJECT,
                    0,
                    -16,  # OBJID_NATIVEOM
                    win32con.SMTO_ABORTIFHUNG,
                    2000,
                )
                lresult = response[1] if isinstance(response, tuple) else response
                dispatch = pythoncom.ObjectFromLresult(
                    int(lresult),
                    pythoncom.IID_IDispatch,
                    0,
                )
                application = getattr(win32_client.Dispatch(dispatch), "Application")
                if _excel_process_id(application) not in eligible_pids:
                    continue
                if Path(str(application.Path)).resolve() != executable.parent:
                    continue
                return application
            except Exception as exc:
                _lookup_diagnostic(diagnostics, 'window_native_object', exc)
                continue
    return None


def _open_excel_application(
    win32_client: Any,
    executable: Path,
    *,
    owned_pid_file: Path | None = None,
    startup_route: str | None = None,
) -> tuple[Any, str]:
    """Create and verify a private Excel instance without touching user Excel.

    ``GetActiveObject`` is intentionally absent.  Under concurrency it can bind
    a worker to a user's workbook or to another runtime worker.  A DispatchEx
    result is accepted only when its PID did not exist before this call; only
    that recorded PID may later be terminated.
    """

    existing_pids = _excel_process_ids()
    last_error: Exception | None = None
    route = (startup_route if startup_route is not None else os.getenv("DF_PROCESSING_EXCEL_STARTUP_ROUTE", "auto")).strip().casefold()
    if route not in {"auto", "explicit"}:
        raise ValueError("DF_PROCESSING_EXCEL_STARTUP_ROUTE must be auto or explicit")
    registered_server = _registered_excel_server()
    # Only skip on positive evidence of WPS. Unknown/correct registrations keep
    # the verified DispatchEx route. Explicit fallback STILL verifies PID,
    # creation time, executable, and the private bootstrap workbook.
    skip_dispatch = route == "explicit" or ntpath.basename(registered_server).casefold() == "et.exe"
    if skip_dispatch:
        _record_runtime_timing({"event": "excel_dispatch_skipped",
            "reason": "configured_explicit_route" if route == "explicit" else "registered_wps_server"})
    for _attempt in range(0 if skip_dispatch else 3):
        application = None
        owned_pid = 0
        try:
            # Excel is an out-of-process server. pywin32's default also allows
            # in-process servers/handlers; do not let another Office provider
            # intercept that path before our binary identity check.
            application = win32_client.DispatchEx("Excel.Application", clsctx=4)  # CLSCTX_LOCAL_SERVER
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                try:
                    raw_pid = _excel_process_id(application)
                    if raw_pid in existing_pids:
                        application = None
                        raise _PrivateExcelOwnershipError("DispatchEx reused a pre-existing Excel process")
                    owned_pid = _capture_owned_pid(raw_pid)
                    # Persist proof before any further COM call can block. The
                    # parent watchdog may clean up only this verified identity.
                    _write_owned_pid_file(owned_pid_file, [owned_pid])
                    _register_product_job(owned_pid)
                    registered_path = str(application.Path).strip()
                    registered_root = Path(registered_path).resolve()
                    if registered_root != executable.parent or Path(owned_pid.image) != executable:
                        raise _PrivateExcelOwnershipError(
                            f"private automation server is not the configured Microsoft Excel: "
                            f"COM.Path={registered_path!r}, image={owned_pid.image!r}, expected={str(executable)!r}"
                        )
                    binding = {"route":"dispatch", "actual_pid":int(owned_pid),
                               "image":owned_pid.image,"created":owned_pid.created}
                    _write_owned_pid_file(owned_pid_file, [owned_pid], binding=binding)
                    _record_runtime_timing({"event":"excel_binding", **binding})
                    _start_owned_window_guard(owned_pid)
                    # Only touch presentation after proving private ownership;
                    # callers must not have to wait for workbook setup to hide it.
                    application.Visible = False
                    verified = application
                    application = None
                    return verified, "verified_private_com_dispatch"
                except _PrivateExcelOwnershipError:
                    raise
                except Exception as exc:
                    last_error = exc
                    time.sleep(0.1)
            raise RuntimeError(f"private Excel did not become ready: {last_error}")
        except Exception as exc:
            last_error = exc
            _record_runtime_timing({"event": "excel_dispatch_rejected", "attempt": _attempt,
                "error": f"{type(exc).__name__}: {exc}"})
        finally:
            if application is not None and isinstance(owned_pid, _OwnedPID) and owned_pid not in existing_pids:
                try:
                    application.Quit()
                except Exception:
                    pass
                application = None
                if not _wait_for_owned_excel_exit([owned_pid], timeout_sec=5):
                    _terminate_owned_excel_processes([owned_pid])
            # A process not proven through this COM object's HWND is never
            # treated as ours, even if it appeared during the same interval.
            existing_pids.update(_excel_process_ids())
        # Retrying a proven wrong/private-ownership binding cannot make that
        # object safe. Use the existing verified explicit-binary fallback.
        # Transient COM startup failures still retain their original retries.
        if isinstance(last_error, _PrivateExcelOwnershipError):
            break
        time.sleep(0.25)

    # Some machines register Excel.Application to WPS.  Start the configured
    # Microsoft binary with a private bootstrap workbook and bind it through
    # the Running Object Table instead of changing the user's COM/file
    # associations or calling the ambiguous GetActiveObject API.
    bootstrap_root = (
        owned_pid_file.parent
        if owned_pid_file is not None
        else Path(tempfile.mkdtemp(prefix="tableflow-excel-bootstrap-"))
    )
    bootstrap_root.mkdir(parents=True, exist_ok=True)
    bootstrap_path = bootstrap_root / f"bootstrap-{uuid.uuid4().hex}.xlsx"
    bootstrap = Workbook()
    bootstrap.save(bootstrap_path)
    bootstrap.close()
    startupinfo = None
    if os.name == "nt":
        # CREATE_NO_WINDOW only suppresses console windows. Excel is a GUI
        # process, so its first window needs an explicit hidden startup state.
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startupinfo.wShowWindow = subprocess.SW_HIDE
    process = subprocess.Popen(  # noqa: S603
        [str(executable), "/x", "/automation", str(bootstrap_path)],
        startupinfo=startupinfo,
        creationflags=int(getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        launched = _capture_owned_pid(process.pid)
        if Path(launched.image) != executable:
            raise _PrivateExcelOwnershipError('Launched process image does not match configured Excel')
        _register_product_job(launched)
    except BaseException:
        # Popen holds this exact child process handle on Windows, unlike a
        # later taskkill by a potentially recycled numeric PID.
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=5)
        raise
    owned_pids = [launched]
    _write_owned_pid_file(owned_pid_file, owned_pids)
    _start_owned_window_guard(launched)
    deadline = time.monotonic() + 25.0
    while time.monotonic() < deadline:
        try:
            if process.poll() is not None:
                raise _PrivateExcelOwnershipError('Launched Excel exited; refusing to adopt another process')
            if not _same_identity(launched, _capture_owned_pid(process.pid)):
                raise _PrivateExcelOwnershipError('Launched Excel identity changed')
            eligible_pids = {int(launched)}
            application = _find_excel_application_by_window(
                win32_client, executable, eligible_pids=eligible_pids
            ) or _find_running_excel_application(
                win32_client, executable, eligible_pids=eligible_pids, bootstrap_path=bootstrap_path
            )
            if application is None:
                raise RuntimeError("private Microsoft Excel is not yet registered")
            actual_pid = _excel_process_id(application)
            if actual_pid != int(launched):
                raise _PrivateExcelOwnershipError('Binding PID differs from launched Excel')
            if not _application_has_bootstrap(application, bootstrap_path):
                raise RuntimeError('Owned Excel has not opened its private bootstrap')
            binding = {"route":"explicit", "launched_pid":int(launched), "actual_pid":actual_pid,
                       "image":launched.image, "created":launched.created,
                       "bootstrap":str(bootstrap_path.resolve())}
            _write_owned_pid_file(owned_pid_file, owned_pids, binding=binding)
            _record_runtime_timing({"event":"excel_binding", **binding})
            application.Visible = False
            return application, "verified_explicit_excel_rot_binding"
        except _PrivateExcelOwnershipError as exc:
            last_error = exc
            break
        except Exception as exc:
            last_error = exc
            time.sleep(0.25)
    _terminate_owned_excel_processes(owned_pids)
    raise RuntimeError(f"could not start a verified private Excel instance: {last_error}")


def _application_has_bootstrap(application, bootstrap_path):
    expected = bootstrap_path.resolve()
    return any(Path(str(book.FullName)).resolve() == expected for book in application.Workbooks)


def _timed_excel_action(stage, action):
    started = time.monotonic()
    started_ns = time.time_ns()
    outcome = "ok"
    try:
        return action()
    except BaseException:
        outcome = "error"
        raise
    finally:
        _record_runtime_timing({"event": "excel_call", "stage": stage,
            "started_at_ns": started_ns, "finished_at_ns": time.time_ns(),
            "seconds": time.monotonic() - started, "outcome": outcome})


def _retry_excel_call(action, *, stage: str, pump_messages=None, retry_events=None):
    return _timed_excel_action(stage, lambda: _retry_excel_call_impl(action,
        stage=stage, pump_messages=pump_messages, retry_events=retry_events))


def _retry_excel_call_impl(action, *, stage: str, pump_messages=None, retry_events=None):
    """Retry only COM's explicit busy/rejected replies, never arbitrary failures.

    Retry the individual COM operation, not workbook generation or a whole
    calculation batch. The enclosing subprocess retains its overall deadline.
    """
    deadline = time.monotonic() + 5.0
    for attempt in range(8):
        try:
            return action()
        except Exception as exc:
            hresult = getattr(exc, "hresult", None)
            if hresult is None and exc.args and isinstance(exc.args[0], int):
                hresult = exc.args[0]
            code = (hresult & 0xFFFFFFFF) if isinstance(hresult, int) else None
            if code not in {0x80010001, 0x8001010A} or attempt == 7 or time.monotonic() >= deadline:
                raise
            if retry_events is not None:
                retry_events.append({"stage": stage, "hresult": code})
            if pump_messages is not None:
                pump_messages()
            time.sleep(min(0.1 * (attempt + 1), 0.5))


def calculate_open_workbook(
    application: Any,
    workbook: Any,
    workbook_path: str | Path,
    *,
    calculation_method: str = "automatic",
    timeout_sec: int | float = 45,
    retry_call=None,
    pump_messages=None,
) -> dict[str, Any]:
    """Calculate one already-open workbook using the shared Excel policy.

    The native workbook service and the disposable-copy worker must agree on
    what "calculation finished" means.  This helper deliberately mirrors the
    worker's manual-mode, iteration and explicit calculation sequence.
    Non-iterative workbooks require ``CalculationState == xlDone``. Iterative
    Excel can remain xlPending after a synchronous calculation pass returns;
    that case needs explicit completion evidence, not a fabricated xlDone.
    The internal ``full`` mode is
    used for input baselines to replace load-time scheduling flags with an
    explicit CalculateFull call. It does not save or close the workbook;
    its caller owns those lifecycle boundaries.
    """

    method = str(calculation_method or "automatic").strip().casefold()
    if method not in {"automatic", "full", "full_rebuild"}:
        raise ValueError(f"unsupported Excel calculation method: {calculation_method}")
    call = retry_call or _retry_excel_call
    pump = pump_messages or (lambda: None)
    pending_stall_seconds = float(os.getenv('TABLEFLOW_EXCEL_PENDING_STALL_SECONDS', '30'))
    if not math.isfinite(pending_stall_seconds) or pending_stall_seconds < 0:
        raise ValueError('TABLEFLOW_EXCEL_PENDING_STALL_SECONDS must be finite and nonnegative')
    started = time.monotonic()
    timeout = max(0.1, float(timeout_sec))

    # Keep the same iteration semantics as the existing isolated Excel worker.
    call(
        lambda: setattr(application, "Calculation", -4135),
        stage="manual_mode",
    )
    settings = _apply_workbook_iteration_settings(application, Path(workbook_path), call)
    iteration = settings["iteration_enabled"]
    # Excel application properties outlive a workbook in a batch. Reset absent
    # iteration limits to documented OOXML defaults, rather than inherit the
    # previous file's settings. Do not change precision or date systems.
    explicit_pass_returned = False
    effective_method = method
    if iteration:
        # One pass, under the workbook's own iteration limits. Switching to
        # automatic and then calling CalculateFull would perform extra passes
        # on non-convergent circular formulas. Save must not run another pass.
        call(lambda: setattr(application, "CalculateBeforeSave", False), stage="iteration_save_policy")
        effective_method = "full_rebuild" if method == "full_rebuild" else "full"
    if effective_method == "full_rebuild" and callable(
        getattr(application, "CalculateFullRebuild", None)
    ):
        call(
            lambda: application.CalculateFullRebuild(),
            stage="full_rebuild",
        )
        explicit_pass_returned = True
    elif effective_method == "full":
        # A freshly opened input baseline can contain stale saved caches.
        # Calculate explicitly instead of relying on automatic scheduling.
        call(lambda: application.CalculateFull(), stage="full_calculation")
        explicit_pass_returned = True
    else:
        call(
            lambda: setattr(application, "Calculation", -4105),
            stage="automatic_mode",
        )

    deadline = started + timeout
    last_state = None
    states: list[int] = []
    completion = "xl_done"
    background_absent = False
    pending_since = None
    while True:
        last_state = int(call(
            lambda: application.CalculationState,
            stage="calculation_state",
        ))
        if not states or states[-1] != last_state:
            states.append(last_state)
        if last_state == 0:  # Excel's xlDone
            break
        if (pending_stall_seconds > 0 and last_state == 2 and not iteration
                and not explicit_pass_returned and 1 not in states):
            if pending_since is None:pending_since = time.monotonic()
            if time.monotonic() - pending_since >= min(pending_stall_seconds, timeout):
                # This is failure, NOT completion. Only the copy-owning caller
                # may restore bytes and retry once in a clean, manual process.
                raise ExcelCalculationStalled('Automatic Excel calculation stayed xlPending without observed calculation progress')
        else:
            pending_since = None
        if iteration and explicit_pass_returned and last_state == 2:
            # This is NOT "pending always means done". No asynchronous data
            # source may dirty cells after the returned explicit pass. Unknown
            # COM state, connections, query tables or an unready app retain the
            # strict timeout path. The subprocess watchdog also still applies.
            background_absent = _iteration_has_no_background_work(application, call)
            if background_absent:
                completion = "iteration_pass_returned"
                break
        if time.monotonic() >= deadline:
            raise TimeoutError(
                f"Excel calculation did not reach done state: state remained {last_state}"
            )
        pump()
        time.sleep(0.1)

    return {
        "calculation_method": method,
        "effective_calculation_method": effective_method,
        "calculation_state": last_state,
        "completion_basis": completion,
        "explicit_pass_returned": explicit_pass_returned,
        "background_work_absent": background_absent,
        "iteration_convergence": "not_asserted" if iteration else "not_applicable",
        "calculation_seconds": round(time.monotonic() - started, 3),
        "iteration_enabled": bool(iteration),
        "calculation_settings": settings,
        "calculation_states": states,
        "circular_reference": _observe_circular_reference(application, workbook, call),
    }


def _observe_circular_reference(application, workbook, call) -> dict[str, Any]:
    """Read Excel's own diagnostic without changing formulas, sheets or policy.

    Worksheet.CircularReference reports the first cycle on that sheet. A missing
    report is not proof of acyclicity, especially with intentional iteration.
    Inspection failure must never discard a successfully calculated workbook.
    """
    def inspect():
        if workbook is None:
            return {"status": "unavailable", "reason": "workbook_unavailable"}
        cells, failures, scanned, truncated = [], 0, 0, False
        for sheet in workbook.Worksheets:
            if scanned >= 128 or len(cells) >= 3:
                truncated = True
                break
            scanned += 1
            try:
                circular = sheet.CircularReference
                if circular is None:
                    continue
                if str(circular.Parent.Parent.FullName).casefold() != str(workbook.FullName).casefold():
                    failures += 1
                    continue
                cells.append({"sheet": str(circular.Parent.Name), "address": str(circular.Address)})
            except Exception:
                failures += 1
        result = {"status": "detected" if cells else "unavailable" if failures else "not_reported",
                  "coverage": "excel_first_reference_per_sheet", "sheets_checked": scanned}
        if cells:
            result.update(cells=cells, guidance="Trace these cycles and affected results. Preserve intentional iteration; calculation completion is not proof of valid values.")
        if failures:
            result["unavailable_sheets"] = failures
        if truncated:
            result["truncated"] = True
        return result
    try:
        return call(inspect, stage="circular_reference_diagnostic")
    except Exception as exc:
        return {"status": "unavailable", "reason": type(exc).__name__}


def _iteration_has_no_background_work(application, call) -> bool:
    """Conservative pending-state gate, not an asynchronous refresh engine."""
    def inspect():
        if not bool(application.Ready):
            return False
        for book in application.Workbooks:
            if int(book.Connections.Count) != 0:
                return False
            for sheet in book.Worksheets:
                if int(sheet.QueryTables.Count) != 0:
                    return False
        return True
    try:
        return call(inspect, stage="iteration_background_check") is True
    except Exception:
        # An unavailable property cannot authorize completion.
        return False


def calculation_pass_complete(report: Any) -> bool:
    """Validate host completion facts; never equate them with a correct answer."""
    if not isinstance(report, dict):
        return False
    if report.get("calculation_state") == 0:
        return True  # Includes existing xlDone receipts.
    return (
        report.get("calculation_state") == 2
        and report.get("completion_basis") == "iteration_pass_returned"
        and report.get("iteration_enabled") is True
        and report.get("explicit_pass_returned") is True
        and report.get("background_work_absent") is True
        and report.get("effective_calculation_method") in {"full", "full_rebuild"}
    )


def _saved_calculation_policy(path: Path) -> dict[str, str | None]:
    with zipfile.ZipFile(path) as archive:
        node = ET.fromstring(archive.read("xl/workbook.xml")).find("{*}calcPr")
    return {key: node.get(key) if node is not None else None
            for key in ("calcMode", "calcOnSave", "iterate", "iterateCount", "iterateDelta")}


def _restore_saved_calculation_policy(path: Path, policy: dict[str, str | None]) -> None:
    """After Close only: do not publish worker-only manual/save mode changes.

    Preserve source iteration settings as well as worker-only scheduling policy.
    No formula, cache, precision or date setting is changed. Partial policies
    from older callers change only their supplied keys, never omitted settings.
    Absent OOXML attributes stay absent (including the default automatic mode).
    """
    with zipfile.ZipFile(path) as archive:
        info = archive.infolist()
        parts = {item.filename: archive.read(item.filename) for item in info}
    xml = parts["xl/workbook.xml"]
    node = ET.fromstring(xml).find("{*}calcPr")
    if node is None:
        if any(value is not None for value in policy.values()):
            raise ValueError("saved workbook lost its calculation policy element")
        return
    keys = tuple(key for key in ("calcMode", "calcOnSave", "iterate", "iterateCount", "iterateDelta") if key in policy)
    if all(node.get(key) == policy[key] for key in keys):
        return
    # Patch only the requested attributes. Re-serializing workbook.xml with ElementTree
    # can discard namespace declarations used by mc:Ignorable/extension content.
    match = re.search(rb'<(?:[A-Za-z_][\w.-]*:)?calcPr\b[^>]*>', xml)
    if match is None:
        raise ValueError("cannot locate saved calculation policy")
    tag = match.group(0)
    for key in keys:
        value = policy.get(key)
        if key == "calcMode":
            valid = value in {None, "auto", "manual", "autoNoTable"}
        elif key in {"calcOnSave", "iterate"}:
            valid = value in {None, "0", "1", "false", "true"}
        elif value is None:
            valid = True
        elif key == "iterateCount":
            valid = bool(re.fullmatch(r"[0-9]+", value)) and 0 <= int(value) <= 4294967295
        else:
            # XML numeric spelling is retained; it cannot inject attributes.
            valid = bool(re.fullmatch(r"[+]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?", value))
        if not valid:
            raise ValueError(f"invalid original calculation policy: {key}")
        tag = re.sub(rb'\s+' + key.encode() + rb'''\s*=\s*(?:"[^"]*"|'[^']*')''', b'', tag)
        if value is not None:
            end = 2 if tag.endswith(b'/>') else 1
            tag = tag[:-end] + f' {key}="{value}"'.encode() + tag[-end:]
    parts["xl/workbook.xml"] = xml[:match.start()] + tag + xml[match.end():]
    # Same-volume replacement; failure leaves the saved file intact.
    fd, name = tempfile.mkstemp(prefix="calc-policy-", suffix=".xlsx", dir=path.parent)
    os.close(fd)
    pending = Path(name)
    try:
        with zipfile.ZipFile(pending, "w") as archive:
            for item in info:
                archive.writestr(item, parts[item.filename])
        pending.replace(path)
    finally:
        pending.unlink(missing_ok=True)


def _excel_open_path(path: str | Path) -> str:
    """COM needs Win32 paths, not Python's extended-length filesystem syntax."""
    value = str(path)
    if value.startswith("\\\\?\\UNC\\"):
        value = "\\\\" + value[8:]
    elif value.startswith("\\\\?\\"):
        value = value[4:]
    if value.startswith("\\\\.\\") or not ntpath.isabs(value):
        raise ValueError("Excel requires an absolute filesystem path")
    return ntpath.normpath(value)



def _reassert_hidden(excel: Any, workbook: Any) -> dict[str, Any]:
    """Re-hide Excel after a workbook loads, and mute its UI channels.

    Setting Application.Visible = False before opening is not sufficient: Excel
    can re-show its frame once a workbook loads, which is the window that pops up
    during long runs. Re-assert on the application and on every workbook window.
    Every step is best effort so a property Excel refuses cannot fail a refresh.
    """

    facts: dict[str, Any] = {}
    for name, value in (
        ("Visible", False),
        ("ScreenUpdating", False),
        ("DisplayAlerts", False),
        ("EnableEvents", False),
    ):
        try:
            setattr(excel, name, value)
            facts[name] = value
        except Exception as exc:  # noqa: BLE001
            facts[name] = type(exc).__name__
    hidden = 0
    try:
        for index in range(1, int(workbook.Windows.Count) + 1):
            try:
                workbook.Windows(index).Visible = False
                hidden += 1
            except Exception:  # noqa: BLE001
                continue
    except Exception:  # noqa: BLE001
        pass
    facts["workbook_windows_hidden"] = hidden
    return facts

def _apply_structure_edits(workbook, edits, call):
    """Whole-axis edits delegated to Excel, never translated with regexes."""
    # Validate all sheet names before mutating this disposable workbook.
    sheets = {edit["sheet"]: call("structure_sheet", lambda name=edit["sheet"]:
                                 workbook.Worksheets.Item(name)) for edit in edits}
    for edit in edits:
        sheet = sheets[edit["sheet"]]
        start, end = edit["index"], edit["index"] + edit["count"] - 1
        if edit["axis"] == "row":
            target = call("structure_range", lambda: sheet.Rows(f"{start}:{end}"))
        else:
            from openpyxl.utils.cell import get_column_letter
            address = f"{get_column_letter(start)}:{get_column_letter(end)}"
            target = call("structure_range", lambda: sheet.Columns(address))
        # Mutation is intentionally not busy-retried: never risk double insert.
        if edit["action"] == "insert":
            target.Insert()
        else:
            target.Delete()


def _worker(
    paths: Sequence[str],
    executable: str,
    *,
    calculation_timeout_sec: int = 45,
    calculation_method: str = "automatic",
    owned_pid_file: Path | None = None,
    structure_plan: dict[str, list[dict[str, Any]]] | None = None,
    state_path: Path | None = None,
    task_excel_host: Path | None = None,
) -> int:
    try:
        import pythoncom  # type: ignore[import-untyped]
        import win32com.client  # type: ignore[import-untyped]
    except ImportError as exc:
        print(json.dumps({"processed": 0, "failures": [{"error": str(exc)}]}))
        return 2

    pythoncom.CoInitialize()
    excel = None
    workbook = None
    processed = 0
    failures: list[dict[str, str]] = []
    items: list[dict[str, Any]] = []
    startup_method = ""
    engine_identity = None
    owned_pids: list[int] = []
    session_owned_pids: list[int] = []
    owned_process_exit_confirmed = False
    retry_events: list[dict[str, Any]] = []
    stage = "startup"
    stage_timings: list[dict[str, Any]] = []
    current_file = ""

    def persist():
        if state_path is not None:
            pending = state_path.with_suffix(".tmp")
            pending.write_text(json.dumps({"last_stage": stage, "current_file": current_file,
                "items": items, "failures": failures, "stage_timings": stage_timings,
                "processed": processed}, ensure_ascii=False), encoding="utf-8")
            pending.replace(state_path)

    def call(name, action):
        nonlocal stage
        stage = name
        started = time.monotonic()
        persist()
        outcome = "ok"
        try:
            return _retry_excel_call(action, stage=name,
                pump_messages=pythoncom.PumpWaitingMessages, retry_events=retry_events)
        except BaseException:
            outcome = "error"
            raise
        finally:
            event = {"stage": name, "file": current_file, "seconds": time.monotonic() - started, "outcome": outcome}
            if stage_timings and stage_timings[-1].get("stage") == name and stage_timings[-1].get("file") == current_file and name == "calculation_state":
                stage_timings[-1]["seconds"] += event["seconds"]
                stage_timings[-1]["samples"] = stage_timings[-1].get("samples", 1) + 1
            else:
                stage_timings.append(event)
            _record_runtime_timing({"event": "excel_stage", **event})
            persist()
    try:
        persist()
        started = time.monotonic()
        excel, startup_method, task_excel_host = _acquire_excel_application(
            win32com.client, Path(executable).resolve(), task_excel_host=task_excel_host,
            owned_pid_file=owned_pid_file, timeout_sec=min(5.,calculation_timeout_sec))
        stage_timings.append({"stage": "task_host_attach" if task_excel_host is not None else "startup",
                              "seconds": time.monotonic() - started, "outcome": "ok"})
        owned_pids = _read_owned_pid_file(owned_pid_file)
        session_owned_pids = (_read_owned_pid_file(task_excel_host / 'owned.json')
                              if task_excel_host is not None else owned_pids)
        engine_identity = {"path": str(excel.Path), "version": str(excel.Version),
            "owned_pid": _excel_process_id(excel), "executable": str(executable)}
        call("configure_visible", lambda: setattr(excel, "Visible", False))
        call("configure_alerts", lambda: setattr(excel, "DisplayAlerts", False))
        call("configure_links", lambda: setattr(excel, "AskToUpdateLinks", False))
        call("configure_events", lambda: setattr(excel, "EnableEvents", False))
        call("configure_macros", lambda: setattr(excel, "AutomationSecurity", 3))
        for raw_path in paths:
            workbook = None
            saved_policy = None
            current_file = Path(raw_path).name
            workbook_started = time.monotonic()
            try:
                path = Path(raw_path).resolve()
                saved_policy = _saved_calculation_policy(path)
                # Open in manual mode after clearing only scheduler flags on
                # this disposable copy.  Switching to automatic once requests
                # one normal Excel calculation without FullRebuild's redundant
                # dependency-tree rebuild.
                call("manual_mode", lambda: setattr(excel, "Calculation", -4135))
                stage = "prepare_copy"
                if __package__:
                    from .ooxml_preflight import repair_unbound_legacy_drawings
                else:
                    from ooxml_preflight import repair_unbound_legacy_drawings
                preflight = repair_unbound_legacy_drawings(path)
                _clear_recalculation_scheduler_flags(path)
                workbook = call("open", lambda: excel.Workbooks.Open(
                    _excel_open_path(path),
                    UpdateLinks=0,
                    ReadOnly=False,
                    IgnoreReadOnlyRecommended=True,
                ))
                call("reassert_hidden", lambda: _reassert_hidden(excel, workbook))
                if structure_plan and path.name in structure_plan:
                    stage = "structure_edit"
                    _apply_structure_edits(workbook, structure_plan[path.name], call)
                calculation = calculate_open_workbook(excel, workbook, path,
                    calculation_method=calculation_method, timeout_sec=calculation_timeout_sec,
                    retry_call=lambda action, *, stage: call(stage, action),
                    pump_messages=pythoncom.PumpWaitingMessages)
                call("save", lambda: workbook.Save())
                processed += 1
                items.append({"file": path.name, "ok": True, "saved": True, "calculation": calculation,
                    **({'ooxml_preflight':preflight} if any(preflight.values()) else {})})
                persist()
            except Exception as exc:
                failure = {
                    "file": Path(raw_path).name,
                    "error": f"{type(exc).__name__}: {exc}",
                    "stage": stage,
                    'recovery_kind':_exception_recovery_kind(exc, stage),
                    'elapsed_seconds':time.monotonic()-workbook_started,
                }
                failures.append(failure)
                items.append({**failure, "ok": False})
            finally:
                if workbook is not None:
                    try:
                        call("close", lambda: workbook.Close(SaveChanges=False))
                        if saved_policy is not None and items and items[-1].get("ok"):
                            call("restore_calculation_policy", lambda: _restore_saved_calculation_policy(path, saved_policy))
                    except Exception as exc:
                        failure = {"file": Path(raw_path).name, "stage": stage,
                                   "error": f"{type(exc).__name__}: {exc}",
                                   'recovery_kind':_exception_recovery_kind(exc, stage),
                                   'elapsed_seconds':time.monotonic()-workbook_started}
                        failures.append(failure)
                        # Do not let a cleanup exception hide the next file's
                        # outcome or bypass the outer owned-process cleanup.
                        if items and items[-1].get("file") == Path(raw_path).name:
                            if items[-1].get('ok'):
                                items[-1].update(stage=stage,recovery_kind=failure['recovery_kind'],
                                    elapsed_seconds=failure['elapsed_seconds'])
                            items[-1]["cleanup_error"] = failure
                            items[-1]["ok"] = False
                            items[-1]["error"] = failure["error"]
                        persist()
                    finally:
                        workbook = None
                if items and items[-1].get('file') == Path(raw_path).name:
                    # Include Open/Save/Close time when computing this copy's
                    # remaining allowance; do not grant a new full timeout.
                    items[-1]['elapsed_seconds'] = time.monotonic() - workbook_started
    except Exception as exc:
        failures.append({"file": "", "stage": stage, "error": f"{type(exc).__name__}: {exc}"})
    finally:
        if excel is not None:
            try:
                if task_excel_host is None:
                    call("quit", lambda: excel.Quit())
                else:
                    call('task_host_release', lambda: _verify_task_excel_idle(excel, task_excel_host))
            except Exception as exc:
                failures.append({"file": "", "stage": stage, "error": f'{type(exc).__name__}: {exc}',
                    'recovery_kind':_exception_recovery_kind(exc, stage)})
        excel = None
        pythoncom.CoUninitialize()
        if task_excel_host is not None and failures:
            _invalidate_task_excel(task_excel_host)
        if not _wait_for_owned_excel_exit(owned_pids, timeout_sec=20):
            _terminate_owned_excel_processes(owned_pids)
            _wait_for_owned_excel_exit(owned_pids, timeout_sec=5)
        # Empty/PID-only ownership records cannot prove which process exited.
        # A healthy shared host deliberately stays alive, so lease release is
        # not equivalent to this stronger proof required after a COM failure.
        owned_process_exit_confirmed = bool(session_owned_pids) and all(
            isinstance(pid, _OwnedPID) and not _owned_process_still_present(pid)
            for pid in session_owned_pids)
        if owned_pid_file is not None and not any(
            _owned_process_still_present(pid)
            for pid in owned_pids
        ):
            owned_pid_file.unlink(missing_ok=True)
    print(
        json.dumps(
            {
                "ok": not failures,
                "processed": processed,
                "failures": failures,
                "items": items,
                "startup_method": startup_method,
                "engine_identity": engine_identity,
                "calculation_method": calculation_method,
                "owned_excel_pid": owned_pids[-1] if owned_pids else None,
                "application_owner": "task_excel_host" if task_excel_host is not None else "recalculation_worker",
                "owned_process_exit_confirmed": owned_process_exit_confirmed,
                "com_retry_count": len(retry_events),
                "com_retry_events": retry_events[:32],
                "stage_timings": stage_timings,
                "last_stage": stage,
            },
            ensure_ascii=False,
        )
    )
    return 0 if not failures else 3


def _main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--worker", action="store_true")
    parser.add_argument('--task-host-owner', type=Path)
    parser.add_argument('--task-excel-host', type=Path)
    parser.add_argument("--excel-exe", default="")
    parser.add_argument("--calculation-timeout-sec", type=int, default=45)
    parser.add_argument(
        "--calculation-method",
        choices=("automatic", "full", "full_rebuild"),
        default="automatic",
    )
    parser.add_argument("--owned-excel-pid-file", type=Path)
    parser.add_argument("--state-path", type=Path)
    parser.add_argument("--structure-plan", type=Path)
    parser.add_argument("paths", nargs="*")
    args = parser.parse_args()
    if args.task_host_owner is not None:
        return _task_host_owner(args.task_host_owner, args.excel_exe, args.calculation_timeout_sec)
    if not args.worker:
        parser.error("this module is an internal worker")
    return _worker(
        args.paths,
        args.excel_exe,
        calculation_timeout_sec=args.calculation_timeout_sec,
        calculation_method=args.calculation_method,
        owned_pid_file=args.owned_excel_pid_file,
        state_path=args.state_path,
        task_excel_host=args.task_excel_host,
        structure_plan=(json.loads(args.structure_plan.read_text(encoding="utf-8"))
                        if args.structure_plan else None),
    )


if __name__ == "__main__":
    raise SystemExit(_main())
