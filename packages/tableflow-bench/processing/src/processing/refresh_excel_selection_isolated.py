"""Refresh generated workbooks through one isolated Excel worker per task.

The generation artifacts stay immutable.  Per-task process isolation prevents
one workbook or one crashed COM server from invalidating the remaining batch,
while a durable manifest makes successful refreshes resumable.
"""

from __future__ import annotations

import argparse
import csv
import ctypes
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Any

def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _read_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    value = json.loads(path.read_text(encoding="utf-8-sig"))
    return value if isinstance(value, dict) else {}


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(value, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    temporary.replace(path)


def _excel_process_id(application: Any) -> int:
    """Return the PID owning an Excel COM application's top-level window."""

    hwnd = int(application.Hwnd)
    pid = ctypes.c_ulong(0)
    ctypes.windll.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    if not pid.value:
        raise RuntimeError("Excel COM application did not expose an owning PID")
    return int(pid.value)


def _write_owned_pid_file(path: Path | None, pids: list[int]) -> None:
    if path is None:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps({"pids": sorted(set(pids))}),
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
    return [
        int(value)
        for value in payload.get("pids") or []
        if str(value).isdigit() and int(value) > 0
    ]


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


def _wait_for_owned_excel_exit(
    pids: list[int],
    *,
    timeout_sec: float = 30.0,
) -> bool:
    """Wait only for Excel processes created by this worker."""

    if os.name != "nt" or not pids:
        return True
    deadline = time.monotonic() + max(1.0, timeout_sec)
    while time.monotonic() < deadline:
        if not any(_process_image_name(pid).casefold() == "excel.exe" for pid in pids):
            return True
        time.sleep(0.25)
    return False


def _terminate_owned_excel_processes(pids: list[int]) -> list[int]:
    """Terminate exact private Excel PIDs; never target Excel by image name."""

    terminated: list[int] = []
    if os.name != "nt":
        return terminated
    for pid in sorted(set(pids)):
        if _process_image_name(pid).casefold() != "excel.exe":
            continue
        completed = subprocess.run(  # noqa: S603
            ["taskkill.exe", "/PID", str(pid), "/T", "/F"],
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            check=False,
            creationflags=int(getattr(subprocess, "CREATE_NO_WINDOW", 0)),
        )
        if completed.returncode == 0:
            terminated.append(pid)
    return terminated


def _open_private_excel(
    win32_client: Any,
    executable: Path,
    *,
    owned_pid_file: Path | None,
) -> tuple[Any, list[int], str]:
    """Use the same verified owned-Excel lifecycle as the regular scorer."""
    from tableflow_bench.processing.scoring import _open_private_scoring_excel

    return _open_private_scoring_excel(
        win32_client, executable, owned_pid_file=owned_pid_file,
    )


def _workbook_requests_iteration(path: Path) -> bool:
    with zipfile.ZipFile(path) as archive:
        workbook_xml = archive.read("xl/workbook.xml").decode(
            "utf-8", errors="replace"
        )
    marker = workbook_xml.split("<calcPr", 1)
    if len(marker) != 2:
        return False
    tag = marker[1].split(">", 1)[0].lower()
    return 'iterate="1"' in tag or 'iterate="true"' in tag


def _formula_cache_inventory(path: Path) -> dict[str, Any]:
    """Audit saved formula-cache presence without claiming cache freshness.

    The inventory is private scoring evidence.  In particular it must not
    change the existing scoring predicate: the compatibility count below is
    the same physical-cache-presence check used by the prior implementation.
    Unsupported formula kinds make semantic coverage unknown, not absent.
    """
    from decimal import Decimal, InvalidOperation
    from xml.etree import ElementTree

    formula_count = 0
    available_cache_count = 0
    known_available_cache_count = 0
    cache_kinds = {
        "numeric": 0,
        "boolean": 0,
        "text": 0,
        "error": 0,
        "unsupported": 0,
        "unavailable": 0,
    }
    unsupported_formula_kinds: dict[str, int] = {}
    unsupported_formula_types = {"array", "dataTable", "shared"}

    with zipfile.ZipFile(path) as archive:
        for name in archive.namelist():
            if not (name.startswith("xl/worksheets/sheet") and name.endswith(".xml")):
                continue
            # Stream cells rather than materializing worksheet XML.  Clearing
            # each completed cell and row bounds retained XML to one row.
            with archive.open(name) as worksheet:
                for _event, element in ElementTree.iterparse(worksheet, events=("end",)):
                    local_name = element.tag.rsplit("}", 1)[-1]
                    if local_name == "row":
                        element.clear()
                        continue
                    if local_name != "c":
                        continue
                    formula = next(
                        (child for child in element if child.tag.rsplit("}", 1)[-1] == "f"),
                        None,
                    )
                    if formula is None:
                        element.clear()
                        continue
                    formula_count += 1
                    value_node = next(
                        (child for child in element if child.tag.rsplit("}", 1)[-1] == "v"),
                        None,
                    )
                    inline_node = next(
                        (child for child in element if child.tag.rsplit("}", 1)[-1] == "is"),
                        None,
                    )
                    cell_type = str(element.attrib.get("t") or "n")
                    formula_type = str(formula.attrib.get("t") or "normal")
                    formula_kind_unsupported = (
                        formula_type in unsupported_formula_types or "cm" in element.attrib
                    )
                    if formula_kind_unsupported:
                        unsupported_key = (
                            "dynamic_array_metadata"
                            if "cm" in element.attrib and formula_type not in unsupported_formula_types
                            else formula_type
                        )
                        unsupported_formula_kinds[unsupported_key] = (
                            unsupported_formula_kinds.get(unsupported_key, 0) + 1
                        )
                    raw_value = None if value_node is None else value_node.text
                    has_value_node = value_node is not None
                    has_inline_text = inline_node is not None

                    # OOXML explicitly represents a cached empty string as a
                    # t="str" cell with an empty <v/>, or with an inline-string
                    # result node.  An empty untyped numeric <v/> is not zero.
                    if cell_type == "str":
                        available = has_value_node or has_inline_text
                    elif cell_type == "inlineStr":
                        available = has_inline_text
                    else:
                        available = has_value_node and raw_value not in (None, "")

                    kind = "unavailable"
                    if available:
                        available_cache_count += 1
                        if formula_kind_unsupported:
                            kind = "unsupported"
                        elif cell_type == "e":
                            kind = "error"
                            known_available_cache_count += 1
                        elif cell_type == "b":
                            if str(raw_value).strip() in {"0", "1"}:
                                kind = "boolean"
                                known_available_cache_count += 1
                            else:
                                # The XML has a physical value node, which
                                # remains part of the legacy cache-presence
                                # count, but its boolean semantics are not
                                # interpretable. Keep that distinction
                                # private and mark semantic coverage unknown.
                                kind = "unsupported"
                        elif cell_type in {"str", "inlineStr", "s"}:
                            kind = "text"
                            known_available_cache_count += 1
                        else:
                            try:
                                Decimal(str(raw_value).strip())
                            except (InvalidOperation, ValueError):
                                kind = "unsupported"
                            else:
                                kind = "numeric"
                                known_available_cache_count += 1
                    cache_kinds[kind] += 1
                    element.clear()

    return {
        "formula_count": formula_count,
        "available_cache_count": available_cache_count,
        "known_available_cache_count": known_available_cache_count,
        "cache_kinds": cache_kinds,
        "unsupported_formula_kinds": unsupported_formula_kinds,
        "coverage_status": (
            "coverage_unknown"
            if unsupported_formula_kinds or cache_kinds["unsupported"]
            else "cache_presence_counted"
        ),
        "freshness": "not_assessed_from_saved_cache",
        "calculation_source": "not_assessed_by_xml_inventory",
    }


def _formula_cache_coverage(path: Path) -> tuple[int, int]:
    """Preserve the legacy scorer tuple while sharing the typed inventory."""
    inventory = _formula_cache_inventory(path)
    return int(inventory["formula_count"]), int(inventory["available_cache_count"])


def _clear_recalculation_scheduler_flags(path: Path) -> None:
    """Clear openpyxl's cache-dirty scheduler flags on a scoring copy only."""

    import re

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
        if temporary.exists():
            temporary.unlink()


def _force_hidden(excel: Any, workbook: Any) -> dict[str, Any]:
    """Keep automation Excel invisible so scoring never shows a window.

    ``Application.Visible = False`` is set before the workbook is opened, but
    Excel can re-show its frame once a workbook loads.  Re-assert the hidden
    state on the application and on every workbook window, and switch off the
    UI/alert channels that can raise a prompt.  Every step is best effort: a
    property Excel refuses to change must not fail the refresh.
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


def _wait_for_calculation(
    excel: Any,
    pythoncom: Any,
    deadline: float,
) -> dict[str, Any] | None:
    """Wait for Excel's calculation to finish; return None when it did.

    The returned mapping, when the wait fails, carries the evidence needed to
    tell a slow calculation apart from a stalled one: ``state_history`` records
    every distinct CalculationState together with the elapsed second it was
    first seen, so xlCalculating (1, genuinely working) is distinguishable from
    xlPending (2, queued but never started).
    """

    started = time.monotonic()
    state_history: list[dict[str, Any]] = []
    while True:
        state = int(getattr(excel, "CalculationState", 0) or 0)
        if state == 0:
            return None
        if not state_history or state_history[-1]["state"] != state:
            state_history.append(
                {"state": state, "at_sec": round(time.monotonic() - started, 1)}
            )
        if time.monotonic() >= deadline:
            return {
                "state_history": state_history,
                "waited_sec": round(time.monotonic() - started, 1),
                "mode": int(getattr(excel, "Calculation", 0) or 0),
                "iteration": bool(getattr(excel, "Iteration", False)),
                "ever_calculating": any(row["state"] == 1 for row in state_history),
            }
        pythoncom.PumpWaitingMessages()
        time.sleep(0.1)


def _calculate_full_worker(
    path: Path, executable: Path, timeout_sec: int, *,
    disable_iteration: bool = False, force_synchronous_rebuild: bool = False,
    owned_pid_file: Path | None = None,
) -> int:
    """Compatibility CLI entry; ownership belongs to the shared SDK worker."""
    result = _run_isolated_calculate_worker(path, executable, timeout_sec=timeout_sec,
        disable_iteration=disable_iteration, force_synchronous_rebuild=force_synchronous_rebuild)
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result.get("ok") else 3


def _run_isolated_calculate_worker(
    path: Path, executable: Path, *, timeout_sec: int,
    disable_iteration: bool, force_synchronous_rebuild: bool,
) -> dict[str, Any]:
    """The standalone scoring CLI uses the same lock/worker as the adapter."""
    import importlib.util
    if disable_iteration:
        return {"ok": False, "processed": 0,
                "error": "official scoring cannot override workbook iteration settings"}
    source = (os.getenv("TABLEFLOW_SCORER_SDK_SOURCE_ROOT") or
              os.getenv("TABLEFLOW_PROCESSING_SDK_SOURCE_ROOT") or
              str(Path(__file__).resolve().parents[2] / "src"))
    module_path = Path(source) / "tableflow/processing/runtime/excel_recalculation.py"
    spec = importlib.util.spec_from_file_location("tableflow_scoring_cli_runtime", module_path)
    runtime = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runtime)
    method = "full_rebuild" if force_synchronous_rebuild else "automatic"
    report = runtime.recalculate_workbook_copies([path], excel_executable=executable,
        timeout_sec=timeout_sec, calculation_method=method)
    ok = report.get("status") == "available" and report.get("cleanup", {}).get("confirmed") is True
    if ok:
        formula_count, cached = _formula_cache_coverage(path)
        ok = not formula_count or cached / formula_count >= 0.95
    else:
        formula_count = cached = None
    stalled = not ok and report.get("cleanup", {}).get("confirmed") is True and any(
        item.get("stage") == "calculation_state" and "TimeoutError" in str(item.get("error"))
        for item in report.get("failures", []))
    return {"ok": ok, "processed": 1 if ok else 0, "recalculation": report,
            "method": method, "stalled": stalled, "formula_count": formula_count,
            "nonempty_formula_cache_count": cached,
            "error": "" if ok else str(report.get("failures") or "formula_cache_coverage_incomplete")}


def _refresh_with_calculate_full(
    path: Path,
    executable: Path,
    *,
    timeout_sec: int = 240,
    disable_iteration: bool = False,
) -> dict[str, Any]:
    attempt = _run_isolated_calculate_worker(
        path,
        executable,
        timeout_sec=timeout_sec,
        disable_iteration=disable_iteration,
        force_synchronous_rebuild=False,
    )
    if not attempt.get("stalled"):
        return attempt
    # Excel's queued automatic calculation never started, and that attempt
    # leaves the instance in a state where a later rebuild comes out wrong.
    # Retry in a fresh process that stays in manual mode throughout and never
    # switches to automatic.
    retry = _run_isolated_calculate_worker(
        path,
        executable,
        timeout_sec=timeout_sec,
        disable_iteration=disable_iteration,
        force_synchronous_rebuild=True,
    )
    retry["stall_retry"] = {
        "primary_method": attempt.get("method"),
        "primary_calculation_stall": attempt.get("calculation_stall"),
    }
    return retry


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-root", type=Path)
    parser.add_argument("--selection", type=Path)
    parser.add_argument("--excel-exe", type=Path, required=True)
    parser.add_argument("--refresh-path", type=Path)
    parser.add_argument("--worker-path", type=Path)
    parser.add_argument("--owned-excel-pid-file", type=Path)
    parser.add_argument("--calculation-timeout-sec", type=int, default=240)
    parser.add_argument(
        "--disable-iteration",
        action="store_true",
        help=(
            "On an immutable scoring copy, disable Excel iterative calculation. "
            "This is an explicit fallback for a candidate that introduced "
            "non-convergent circular formulas; it never changes the raw artifact."
        ),
    )
    parser.add_argument(
        "--force-synchronous-rebuild",
        action="store_true",
        help=(
            "Skip the automatic-calculation attempt and compute with one "
            "blocking CalculateFullRebuild in manual mode.  Used automatically "
            "by the caller when the automatic attempt stalls in xlPending; it "
            "must run in its own fresh Excel process."
        ),
    )
    args = parser.parse_args()

    if args.refresh_path is not None:
        if args.force_synchronous_rebuild:
            refresh = _run_isolated_calculate_worker(args.refresh_path.resolve(), args.excel_exe.resolve(),
                timeout_sec=args.calculation_timeout_sec, disable_iteration=args.disable_iteration,
                force_synchronous_rebuild=True)
        else:
            refresh = _refresh_with_calculate_full(
                args.refresh_path.resolve(), args.excel_exe.resolve(),
                timeout_sec=args.calculation_timeout_sec, disable_iteration=args.disable_iteration)
        print(json.dumps(refresh, ensure_ascii=False))
        return 0 if refresh.get("ok") else 3
    if args.worker_path is not None:
        return _calculate_full_worker(
            args.worker_path.resolve(),
            args.excel_exe.resolve(),
            args.calculation_timeout_sec,
            disable_iteration=args.disable_iteration,
            force_synchronous_rebuild=args.force_synchronous_rebuild,
            owned_pid_file=(
                args.owned_excel_pid_file.resolve()
                if args.owned_excel_pid_file is not None
                else None
            ),
        )
    if args.run_root is None or args.selection is None:
        parser.error("--run-root and --selection are required outside worker mode")

    run_root = args.run_root.resolve()
    selection = json.loads(args.selection.read_text(encoding="utf-8-sig"))
    if not isinstance(selection, list) or not all(
        isinstance(value, str) and value for value in selection
    ):
        raise SystemExit("selection must be a JSON list of task IDs")
    if not args.excel_exe.resolve().is_file():
        raise SystemExit(f"Microsoft Excel is missing: {args.excel_exe}")

    cache_root = run_root / "scoring-cache"
    manifest_path = cache_root / "refresh-manifest.json"
    errors_path = cache_root / "refresh-errors.json"
    prior = _read_json(manifest_path)
    indexed = {
        str(row.get("task_uid")): row
        for row in prior.get("items") or []
        if isinstance(row, dict) and row.get("task_uid")
    }
    errors: list[dict[str, Any]] = []
    rows: dict[str, dict[str, Any]] = dict(indexed)

    def persist_manifest() -> None:
        _write_json(
            manifest_path,
            {
                "schema_version": "tableflow.processing.isolated-excel-refresh.v1",
                "run_root": str(run_root),
                "selection": str(args.selection.resolve()),
                "excel_path": str(args.excel_exe.resolve()),
                "raw_generation_artifacts_unchanged": True,
                "items": [rows[uid] for uid in sorted(rows)],
            },
        )

    for task_uid in selection:
        category, source_id = task_uid.split("/", 1)
        source = (
            run_root
            / "tasks"
            / task_uid.replace("/", "__")
            / "our"
            / "outputs"
            / category
            / f"{source_id}_output.xlsx"
        ).resolve()
        if not source.is_file():
            errors.append(
                {"task_uid": task_uid, "stage": "input", "error": "artifact_missing"}
            )
            continue
        source_sha = _sha256(source)
        target = (cache_root / category / f"{source_id}_output.xlsx").resolve()
        prior_row = rows.get(task_uid) or {}
        if (
            str(prior_row.get("source_sha256")) == source_sha
            and target.is_file()
            and _sha256(target) == str(prior_row.get("refreshed_sha256"))
        ):
            print(json.dumps({"task_uid": task_uid, "status": "reused"}))
            continue

        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
        # A single Excel-scheduled automatic calculation is the primary path.
        # It computes all formulas while avoiding FullRebuild's redundant
        # dependency-tree rebuild and the associated iterative-model stalls.
        refresh = _refresh_with_calculate_full(
            target,
            args.excel_exe.resolve(),
            timeout_sec=args.calculation_timeout_sec,
            disable_iteration=args.disable_iteration,
        )
        if not refresh.get("ok") or int(refresh.get("processed") or 0) != 1:
            errors.append(
                {
                    "task_uid": task_uid,
                    "stage": "excel_refresh",
                    "source_artifact": str(source),
                    "source_sha256": source_sha,
                    "scoring_copy": str(target),
                    "refresh": refresh,
                }
            )
            print(json.dumps({"task_uid": task_uid, "status": "failed"}))
            _wait_for_owned_excel_exit(
                [int(refresh.get("owned_excel_pid") or 0)],
            )
            continue
        rows[task_uid] = {
            "task_uid": task_uid,
            "source_artifact": str(source),
            "source_sha256": source_sha,
            "refreshed_artifact": str(target),
            "refreshed_sha256": _sha256(target),
            "status": "refreshed",
            "refresh": refresh,
        }
        persist_manifest()
        print(json.dumps({"task_uid": task_uid, "status": "refreshed"}))
        if not _wait_for_owned_excel_exit(
            [int(refresh.get("owned_excel_pid") or 0)],
        ):
            errors.append(
                {
                    "task_uid": task_uid,
                    "stage": "excel_shutdown",
                    "error": "private Excel process did not exit within 30 seconds",
                }
            )

    persist_manifest()
    if errors:
        _write_json(
            errors_path,
            {
                "schema_version": "tableflow.processing.isolated-excel-refresh-errors.v1",
                "errors": errors,
            },
        )
    elif errors_path.exists():
        errors_path.unlink()
    missing = [uid for uid in selection if uid not in rows]
    print(
        json.dumps(
            {
                "refreshed": len(selection) - len(missing),
                "selected": len(selection),
                "missing": missing,
                "manifest": str(manifest_path),
            }
        )
    )
    return 0 if not missing else 2


if __name__ == "__main__":
    raise SystemExit(main())
