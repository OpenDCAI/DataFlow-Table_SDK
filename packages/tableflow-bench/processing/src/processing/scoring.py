from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Iterator

from .contracts import NON_VISUAL_CATEGORIES
from .dataset import resolve_data_root
from .runner import read_records, record_provider_failure_reason
from .sdk_source import selected_scoring_source
from tableflow.processing.runtime.ooxml_preflight import stage_public_input


OFFICIAL_VISUAL_MODEL = "glm-4.6v"
OFFICIAL_VISUAL_BASE_URL = "https://open.bigmodel.cn/api/paas/v4"
_EXCEL_REFRESH_LOCK = threading.Lock()
_INTERACTIVE_EXCEL_ERROR = re.compile(
    r"WinError\s*1312|logon session|Cannot start Microsoft Excel automation|"
    r"no usable interactive|COM server.*not ready",
    re.IGNORECASE,
)


def score_backend(
    *,
    data_root: str | Path,
    official_repo: str | Path,
    run_root: str | Path,
    backend: str,
    workers: int = 4,
    refresh_formula_cache: bool = True,
    task_uids: set[str] | None = None,
    visual_api_key: str | None = None,
    visual_base_url: str = OFFICIAL_VISUAL_BASE_URL,
    visual_model: str = OFFICIAL_VISUAL_MODEL,
    visual_sleep_sec: float = 8.0,
) -> dict[str, Any]:
    data_root = resolve_data_root(data_root)
    official_repo = Path(official_repo).expanduser().resolve()
    backend_root = Path(run_root).expanduser().resolve() / backend
    manifest_path = backend_root / "manifest.json"
    selected_uids = task_uids or _manifest_task_uids(manifest_path)
    _assert_generation_ready_for_scoring(backend_root, selected_uids)
    evaluator_path = official_repo / "evaluation" / "evaluation.py"
    evaluator = _load_official_evaluator(evaluator_path)
    score_dir = backend_root / "scores"
    score_dir.mkdir(parents=True, exist_ok=True)
    raw_output_root = backend_root / "outputs"
    scoring_output_root = raw_output_root

    cache_refresh: dict[str, Any] | None = None
    if refresh_formula_cache and any(raw_output_root.rglob("*_output.xlsx")):
        # Microsoft Excel automation is a single shared desktop resource on
        # this host.  Keep recalculation in one lane while allowing the pure
        # official comparisons below to proceed concurrently across tasks.
        with _EXCEL_REFRESH_LOCK:
            cache_refresh = prepare_scoring_outputs_with_excel(
                source_output_root=raw_output_root,
                derived_output_root=score_dir / "official_scoring_inputs" / "outputs",
            )
        _write_json(score_dir / "formula_cache.json", cache_refresh)
        if not cache_refresh["ok"]:
            raise RuntimeError(
                "Formula cache refresh failed; value-based official scoring was not run: "
                + str(cache_refresh.get("error") or cache_refresh.get("failures"))
            )
        scoring_output_root = Path(cache_refresh["derived_output_root"])
    elif refresh_formula_cache:
        # Readiness already distinguishes real agent failures from interrupted
        # generation. No artifacts means no Excel work, not a successful refresh.
        cache_refresh = {"ok": None, "processed": 0, "status": "not_applicable_no_delivered_artifacts"}

    category_results: dict[str, Any] = {}
    category_evaluators: dict[str, Any] = {}
    evaluator_input_preflights: dict[str, list[dict[str, Any]]] = {}
    flat_scores: list[dict[str, Any]] = []
    for category in NON_VISUAL_CATEGORIES:
        category_root = data_root / category
        full_dataset = json.loads(
            (category_root / "dataset.json").read_text(encoding="utf-8-sig")
        )
        dataset = full_dataset
        if selected_uids:
            dataset = [
                row
                for row in dataset
                if f"{category}/{row.get('id')}" in selected_uids
            ]
        output_dir = scoring_output_root / category
        evaluator_category_root, preflight_rows = _prepare_evaluator_inputs(
            category_root=category_root, dataset=dataset, target_root=score_dir / "ei" / category)
        evaluator_input_preflights[category] = preflight_rows
        needs_preflight = any(row["preflight"].get("core_properties_repaired") for row in preflight_rows)
        if dataset and len(dataset) == len(full_dataset) and not needs_preflight:
            official_result, result_path = _run_official_category_cli(
                evaluator_path=evaluator_path,
                category=category,
                model=backend,
                output_dir=output_dir,
                score_dir=score_dir,
                workers=workers,
            )
            scores = list(official_result.get("scores") or [])
            missing_count = int(official_result.get("missing_outputs") or 0)
            category_evaluators[category] = {
                "mode": "official_cli_unmodified",
                "result_path": str(result_path),
                "result_sha256": _sha256(result_path),
            }
        else:
            def evaluate(row: dict[str, Any]) -> tuple[dict[str, Any], bool]:
                return evaluator.process_single_item(
                    row,
                    str(evaluator_category_root),
                    str(output_dir),
                    {},
                    category,
                )

            with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
                evaluated = list(pool.map(evaluate, dataset))
            scores = [score for score, _missing in evaluated]
            missing_count = sum(1 for _score, missing in evaluated if missing)
            category_evaluators[category] = {
                "mode": "official_process_single_item_subset_wrapper",
                "full_category_namespace_preflight": bool(needs_preflight and len(dataset) == len(full_dataset)),
            }
        category_results[category] = _summarize(scores, missing_count)
        flat_scores.extend({"category": category, **score} for score in scores)

    visualization_count = (
        sum(uid.startswith("Visualization/") for uid in selected_uids)
        if selected_uids
        else 24
    )
    visualization = _score_visualization(
        data_root=data_root,
        official_repo=official_repo,
        output_root=scoring_output_root,
        score_dir=score_dir,
        selected_uids=selected_uids,
        selected_count=visualization_count,
        api_key=visual_api_key,
        base_url=visual_base_url,
        model=visual_model,
        sleep_sec=visual_sleep_sec,
    )
    report = {
        "schema_version": "tableflow.processing.official-score.v1",
        "backend": backend,
        "official_evaluator": {
            "path": str(evaluator_path),
            "sha256": _sha256(evaluator_path),
            "git_commit": _git_commit(official_repo),
        },
        "formula_cache": cache_refresh,
        "evaluator_input_preflights": evaluator_input_preflights,
        "categories": category_results,
        "category_evaluators": category_evaluators,
        "overall_non_visual": _summarize(
            flat_scores,
            sum(item["missing_outputs"] for item in category_results.values()),
        ),
        "visualization": visualization,
        "scores": flat_scores,
        "artifact_identities": [
            {"relative_path": str(path.relative_to(raw_output_root)),
             "source_sha256": _sha256(path),
             "scoring_sha256": _sha256(scoring_output_root / path.relative_to(raw_output_root)),
             "scoring_path": str(scoring_output_root / path.relative_to(raw_output_root))}
            for path in sorted(raw_output_root.rglob("*_output.xlsx"))
            if (scoring_output_root / path.relative_to(raw_output_root)).is_file()
        ],
    }
    _write_json(score_dir / "official_non_visual.json", report)
    return report


def _prepare_evaluator_inputs(
    *,
    category_root: Path,
    dataset: list[dict[str, Any]],
    target_root: Path,
) -> tuple[Path, list[dict[str, Any]]]:
    """Stage evaluator-only public inputs without mutating benchmark data.

    A small set of released SpreadsheetBench-2 workbooks contains malformed
    standard OOXML core-property namespace declarations.  Excel can open the
    files, but the released evaluator's XML reader cannot.  The model output,
    golden workbook, and evaluator remain byte-for-byte unchanged; only a
    transactional copy of each public input receives the standard namespace
    preflight already used by the benchmark's frozen-artifact scorer.
    """

    if target_root.exists():
        shutil.rmtree(target_root)
    target_root.mkdir(parents=True, exist_ok=True)
    reports: list[dict[str, Any]] = []
    for row in dataset:
        source_id = str(row.get("id") or "")
        input_relative = Path(str(row["spreadsheet_path"]))
        golden_relative = Path(str(row["golden_response_path"]))
        input_target = target_root / input_relative
        input_target.parent.mkdir(parents=True, exist_ok=True)
        preflight = stage_public_input(
            category_root / input_relative,
            input_target,
        )
        golden_target = target_root / golden_relative
        golden_target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(category_root / golden_relative, golden_target)
        reports.append(
            {
                "id": source_id,
                "input": str(input_relative),
                "golden": str(golden_relative),
                "preflight": preflight,
                "public_data_unchanged": True,
                "official_evaluator_unchanged": True,
            }
        )
    return target_root, reports


def _run_official_category_cli(
    *,
    evaluator_path: Path,
    category: str,
    model: str,
    output_dir: Path,
    score_dir: Path,
    workers: int,
) -> tuple[dict[str, Any], Path]:
    """Run the released evaluator file as-is for a complete category."""

    cwd = score_dir / "official_cli" / category
    cwd.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    result = subprocess.run(
        [
            sys.executable,
            str(evaluator_path),
            "--model",
            model,
            "--dataset",
            category,
            "--outputs-dir",
            str(output_dir),
            "--workers",
            str(max(1, workers)),
        ],
        cwd=cwd,
        env=env,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        check=False,
    )
    (cwd / "stdout.log").write_text(result.stdout, encoding="utf-8")
    (cwd / "stderr.log").write_text(result.stderr, encoding="utf-8")
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()[-2000:]
        raise RuntimeError(
            f"Official evaluator failed for {category} ({result.returncode}): {detail}"
        )
    candidates = sorted(
        (cwd / "results" / category).glob("*_regression.json"),
        key=lambda path: path.stat().st_mtime_ns,
    )
    if not candidates:
        raise RuntimeError(f"Official evaluator produced no JSON for {category}")
    result_path = candidates[-1]
    payload = json.loads(result_path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise RuntimeError(f"Official evaluator produced invalid JSON: {result_path}")
    return payload, result_path


def _score_visualization(
    *,
    data_root: Path,
    official_repo: Path,
    output_root: Path,
    score_dir: Path,
    selected_uids: set[str] | None,
    selected_count: int,
    api_key: str | None,
    base_url: str,
    model: str,
    sleep_sec: float,
) -> dict[str, Any]:
    if selected_count == 0:
        return {"selected_tasks": 0, "status": "not_selected"}
    if not api_key:
        return {
            "selected_tasks": selected_count,
            "status": "pending_official_vlm_key",
            "required_model": OFFICIAL_VISUAL_MODEL,
        }

    evaluator_path = official_repo / "evaluation" / "run_visual_vlm_checklist_eval.py"
    if not evaluator_path.is_file():
        raise FileNotFoundError(f"Official visual evaluator not found: {evaluator_path}")
    manifest_path = data_root / "Visualization" / "dataset.json"
    rows = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
    task_ids = [
        str(row["id"])
        for row in rows
        if not selected_uids or f"Visualization/{row['id']}" in selected_uids
    ]
    if len(task_ids) != selected_count:
        raise RuntimeError(
            "Visualization selection does not match the run manifest: "
            f"expected {selected_count}, found {len(task_ids)}"
        )

    report_path = score_dir / f"official_visual_{model}.json"
    log_dir = score_dir / "official_visual_logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    command = [
        sys.executable,
        str(evaluator_path),
        "--tasks-json",
        str(manifest_path),
        "--output-dir",
        str(output_root / "Visualization"),
        "--report-path",
        str(report_path),
        "--base-url",
        base_url,
        "--model",
        model,
        "--sleep-seconds",
        str(max(0.0, sleep_sec)),
        "--task-ids",
        *task_ids,
    ]
    env = dict(os.environ)
    env["VLM_API_KEY"] = api_key
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    result = subprocess.run(
        command,
        cwd=official_repo,
        env=env,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        check=False,
    )
    (log_dir / "stdout.log").write_text(result.stdout, encoding="utf-8")
    (log_dir / "stderr.log").write_text(result.stderr, encoding="utf-8")
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()[-2000:]
        raise RuntimeError(
            f"Official visual evaluator failed ({result.returncode}): {detail}"
        )
    payload = json.loads(report_path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise RuntimeError(f"Official visual evaluator produced invalid JSON: {report_path}")
    return {
        "selected_tasks": selected_count,
        "status": "scored",
        "official_evaluator": {
            "path": str(evaluator_path),
            "sha256": _sha256(evaluator_path),
            "model": model,
            "base_url": base_url,
        },
        "report_path": str(report_path),
        "summary": payload.get("summary") or {},
    }


def prepare_scoring_outputs_with_excel(
    *,
    source_output_root: Path,
    derived_output_root: Path,
) -> dict[str, Any]:
    """Refresh a disposable scoring copy without mutating generation outputs."""

    source_output_root = source_output_root.expanduser().resolve()
    derived_output_root = derived_output_root.expanduser().resolve()
    if (
        source_output_root == derived_output_root
        or source_output_root in derived_output_root.parents
        or derived_output_root in source_output_root.parents
    ):
        raise ValueError("Raw and derived scoring output roots must not overlap")

    raw_files = sorted(source_output_root.rglob("*_output.xlsx"))
    if not raw_files:
        # Fail loudly and early.  This previously fell through to
        # refresh_with_excel([]) -> {"ok": True, "processed": 0}, so a run whose
        # artifacts were never published was scored against an empty output root
        # and recorded a normal-looking 0.0 with no error signal anywhere.
        return {
            "ok": False,
            "processed": 0,
            "failures": [],
            "error": (
                f"no *_output.xlsx found under {source_output_root}; artifacts were "
                "not published, so value-based official scoring must not run against "
                "an empty output root"
            ),
            "method": "desktop_excel_on_derived_copy",
            "source_output_root": str(source_output_root),
            "derived_output_root": str(derived_output_root),
            "raw_artifacts_unchanged": True,
        }
    raw_hashes = {str(path): _sha256(path) for path in raw_files}
    derived_output_root.parent.mkdir(parents=True, exist_ok=True)
    temporary_root = Path(tempfile.mkdtemp(prefix="score-", dir=derived_output_root.parent))
    if source_output_root.is_dir():
        shutil.copytree(source_output_root, temporary_root, dirs_exist_ok=True)

    derived_files = sorted(temporary_root.rglob("*_output.xlsx"))
    checkpoint_root = derived_output_root.with_name(derived_output_root.name + ".checkpoints")
    policy = _scoring_calculation_identity()
    pending, reused = [], []
    for path in derived_files:
        relative = path.relative_to(temporary_root)
        cached = checkpoint_root / relative
        proof_path = cached.with_suffix(".proof.json")
        proof = _read_scoring_proof(proof_path)
        source_digest = raw_hashes[str(source_output_root / relative)]
        if (proof.get("source_sha256") == source_digest and proof.get("policy") == policy
                and _verified_scoring_item(proof.get("refresh_item", {}))
                and cached.is_file() and _sha256(cached) == proof.get("derived_sha256")):
            shutil.copy2(cached, path)
            reused.append({"file": str(relative), "proof": str(proof_path), "derived_sha256": proof["derived_sha256"]})
        else:
            pending.append(path)
    cache_refresh = refresh_with_excel(pending) if pending else {"ok": True, "processed": 0, "items": [], "failures": []}
    # Persist successful files even if another workbook failed. Never cache a
    # merely readable file or complete-looking but unverified formula cache.
    items = {str(item.get("path") or item.get("file")): item for item in cache_refresh.get("items", [])}
    basename_counts = {p.name: sum(q.name == p.name for q in pending) for p in pending}
    for path in pending:
        relative = path.relative_to(temporary_root)
        item = items.get(str(path)) or items.get(str(relative)) or (
            items.get(path.name) if basename_counts[path.name] == 1 else None)
        if not item or not _verified_scoring_item(item):
            continue
        source_digest = raw_hashes[str(source_output_root / relative)]
        if _sha256(source_output_root / relative) != source_digest:
            continue
        cached = checkpoint_root / relative
        cached.parent.mkdir(parents=True, exist_ok=True)
        temporary_cached = cached.with_name(cached.name + "." + uuid.uuid4().hex + ".tmp")
        shutil.copy2(path, temporary_cached)
        temporary_cached.replace(cached)
        proof = {"schema": "tableflow.scoring-calculation-proof.v1", "source_sha256": source_digest,
                 "derived_sha256": _sha256(path), "policy": policy, "refresh_item": item}
        _atomic_scoring_proof(cached.with_suffix(".proof.json"), proof)
    cache_refresh = {**cache_refresh, "reused": reused, "reused_count": len(reused),
                     "calculation_policy": policy}
    if not cache_refresh.get("ok"):
        return {
            **cache_refresh,
            "method": "desktop_excel_on_derived_copy",
            "source_output_root": str(source_output_root),
            "derived_output_root": str(temporary_root),
            "raw_artifacts_unchanged": all(
                Path(path).is_file() and _sha256(Path(path)) == digest
                for path, digest in raw_hashes.items()
            ),
        }

    changed_raw = [
        path
        for path, digest in raw_hashes.items()
        if not Path(path).is_file() or _sha256(Path(path)) != digest
    ]
    if changed_raw:
        raise RuntimeError(
            "Raw generation artifacts changed during scoring preparation: "
            + ", ".join(changed_raw[:3])
        )
    if derived_output_root.exists():
        # Keep prior scored bytes recoverable; never silently overwrite the
        # evidence behind an earlier report when the input artifact changed.
        previous = derived_output_root.with_name(derived_output_root.name + ".previous-" + uuid.uuid4().hex[:8])
        derived_output_root.replace(previous)
    temporary_root.replace(derived_output_root)
    return {
        **cache_refresh,
        "method": "desktop_excel_on_derived_copy",
        "source_output_root": str(source_output_root),
        "derived_output_root": str(derived_output_root),
        "raw_artifacts_unchanged": True,
    }


def _read_scoring_proof(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def _atomic_scoring_proof(path: Path, proof: dict[str, Any]) -> None:
    # Same-directory atomic replacement, without inflating a long proof basename.
    temporary = path.with_name(".proof-" + uuid.uuid4().hex + ".tmp")
    temporary.write_text(json.dumps(proof, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def _verified_scoring_item(item: dict[str, Any]) -> bool:
    if not isinstance(item, dict):
        return False
    calc = item.get("recalculation") or {}
    if not isinstance(calc, dict):
        return False
    engine = calc.get("engine_identity") or {}
    if not isinstance(engine, dict):
        return False
    cleanup = calc.get("cleanup")
    if not isinstance(cleanup, dict):
        return False
    return (item.get("ok") is True and calc.get("status") == "available"
            and cleanup.get("confirmed") is True
            and bool(engine.get("executable")) and bool(engine.get("version")))


def _scoring_calculation_identity() -> dict[str, Any]:
    runtime = _load_verified_excel_runtime()
    return {"runtime_sha256": _sha256(Path(runtime.__file__)),
            "scoring_sha256": _sha256(Path(__file__)),
            "method": "automatic_then_clean_full_rebuild",
            "requested_engine": os.getenv("TABLEFLOW_BENCH_EXCEL_EXE") or os.getenv("DF_PROCESSING_SDK_EXCEL_EXE", ""),
            "calculation_timeout": os.getenv("TABLEFLOW_BENCH_EXCEL_CALC_TIMEOUT_SEC", "600")}


def refresh_with_excel(paths: list[Path]) -> dict[str, Any]:
    """Refresh formula caches in the benchmark-owned isolated Excel worker."""

    isolated = _refresh_with_isolated_benchmark_excel(paths)
    if isolated is not None:
        return isolated
    return _refresh_with_excel_in_process(paths)


def _refresh_with_excel_in_process(paths: list[Path]) -> dict[str, Any]:
    """Compatibility fallback for SDK snapshots without an Excel worker."""

    if not paths:
        # An empty work list is NOT success.  Reporting ok=True here let a
        # value-based score be produced from nothing; callers must see this as a
        # delivery failure instead of a legitimate zero.
        return {
            "ok": False,
            "processed": 0,
            "failures": [],
            "error": (
                "no workbook matched *_output.xlsx under the scoring output root; "
                "value-based official scoring requires a delivered artifact"
            ),
        }
    try:
        import win32com.client  # type: ignore[import-untyped]
    except ImportError as exc:
        return {
            "ok": False,
            "processed": 0,
            "failures": [],
            "error": f"pywin32 unavailable: {exc}",
        }
    try:
        excel, startup_method = _open_excel_application(win32com.client)
    except Exception as exc:
        return {
            "ok": False,
            "processed": 0,
            "failures": [],
            "error": f"Cannot start desktop Excel: {type(exc).__name__}: {exc}",
        }

    excel.Visible = False
    excel.DisplayAlerts = False
    processed = 0
    failures: list[dict[str, str]] = []
    try:
        for path in paths:
            workbook = None
            try:
                workbook = excel.Workbooks.Open(
                    str(path.resolve()),
                    UpdateLinks=0,
                    ReadOnly=False,
                )
                excel.CalculateFullRebuild()
                workbook.Save()
                processed += 1
            except Exception as exc:
                failures.append(
                    {"path": str(path), "error": f"{type(exc).__name__}: {exc}"}
                )
            finally:
                if workbook is not None:
                    workbook.Close(SaveChanges=False)
    finally:
        excel.Quit()
    return {
        "ok": not failures,
        "processed": processed,
        "failures": failures,
        "startup_method": startup_method,
    }


def _refresh_with_isolated_benchmark_excel(paths: list[Path]) -> dict[str, Any] | None:
    """Bench policy over the SDK's owned worker; no second Excel lifecycle.

    Preserve the existing official cache-coverage requirement and automatic
    then clean-process full-rebuild fallback. A failure never reaches scoring.
    """
    if not paths or os.name != "nt":
        return None
    runtime = _load_verified_excel_runtime()
    executable = runtime.find_microsoft_excel(os.getenv("TABLEFLOW_BENCH_EXCEL_EXE", ""))
    if executable is None:
        return {"ok": False, "processed": 0, "error": "Microsoft Excel executable is unavailable"}
    script = Path(__file__).resolve().parents[2] / "scripts" / "refresh_excel_selection_isolated.py"
    spec = importlib.util.spec_from_file_location("tableflow_scoring_cache_coverage", script)
    coverage = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(coverage)
    timeout = max(30, int(os.getenv("TABLEFLOW_BENCH_EXCEL_CALC_TIMEOUT_SEC", "600")))
    items, failures = [], []
    for path in paths:
        raw_sha = hashlib.sha256(path.read_bytes()).hexdigest()
        result = runtime.recalculate_workbook_copies([path], excel_executable=executable,
            timeout_sec=timeout, calculation_method="automatic")
        failed = list(result.get("failures") or [])
        if (result.get("status") != "available" and result.get("cleanup", {}).get("confirmed") is True
                and any(item.get("stage") == "calculation_state" and "TimeoutError" in str(item.get("error")) for item in failed)):
            first = result
            result = runtime.recalculate_workbook_copies([path], excel_executable=executable,
                timeout_sec=timeout, calculation_method="full_rebuild")
            result["stall_retry"] = first
        item = {"file": path.name, "path": str(path.resolve()), "raw_sha256": raw_sha, "recalculation": result, "ok": False}
        if result.get("status") == "available" and result.get("cleanup", {}).get("confirmed") is True:
            try:
                formula_count, cached = coverage._formula_cache_coverage(path)
                if formula_count and cached / formula_count < 0.95:
                    raise RuntimeError(f"Excel save left formula caches incomplete: {cached}/{formula_count}")
                item.update(ok=True, formula_count=formula_count, nonempty_formula_cache_count=cached,
                            derived_sha256=hashlib.sha256(path.read_bytes()).hexdigest())
            except Exception as exc:
                item["error"] = f"{type(exc).__name__}: {exc}"
        else:
            item["error"] = str(result.get("failures") or result.get("reason") or "recalculation_not_verified")
        items.append(item)
        if not item["ok"]:
            failures.append(item)
    return {"ok": not failures, "processed": sum(bool(item["ok"]) for item in items),
            "items": items, "failures": failures, "startup_method": "shared_owned_excel_runtime",
            "error": "" if not failures else "One or more Excel scoring copies failed to refresh"}


def _refresh_with_interactive_task(
    path: Path,
    *,
    executable: Path,
    timeout_sec: int,
) -> dict[str, Any] | None:
    """Refresh one derived workbook through the logged-in desktop session.

    Excel COM cannot create a desktop application from some service/background
    tokens and returns WinError 1312.  The repository already contains a safe
    `/IT` scheduled-task helper for that boundary.  Use it only after the
    private worker reports this specific session error; all other failures
    retain their normal diagnostics and are never silently retried.
    """

    if os.name != "nt" or str(os.getenv("TABLEFLOW_AUTO_INTERACTIVE_EXCEL", "1")).casefold() in {
        "0",
        "false",
        "no",
        "off",
    }:
        return None
    helper = (
        Path(__file__).resolve().parents[2]
        / "scripts"
        / "refresh_excel_via_interactive_task.ps1"
    )
    if not helper.is_file():
        return {
            "ok": False,
            "processed": 0,
            "error": f"Interactive Excel fallback is unavailable: {helper}",
            "startup_method": "interactive_scheduled_task",
        }
    temporary = path.with_name(
        f".{path.stem}.interactive-{os.getpid()}-{threading.get_ident()}{path.suffix}"
    )
    if temporary.exists():
        temporary.unlink()
    timeout = max(30, min(1800, int(timeout_sec) + 60))
    command = [
        "powershell.exe",
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        str(helper),
        "-SourceWorkbook",
        str(path.resolve()),
        "-DestinationWorkbook",
        str(temporary.resolve()),
        "-TimeoutSeconds",
        str(timeout),
    ]
    try:
        completed = subprocess.run(  # noqa: S603
            command,
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            timeout=timeout + 45,
            creationflags=int(getattr(subprocess, "CREATE_NO_WINDOW", 0)),
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        return {
            "ok": False,
            "processed": 0,
            "error": f"Interactive Excel task timed out: {exc}",
            "startup_method": "interactive_scheduled_task",
        }
    try:
        if completed.returncode != 0 or not temporary.is_file():
            detail = (completed.stderr or completed.stdout or "").strip()
            return {
                "ok": False,
                "processed": 0,
                "error": (
                    f"Interactive Excel task failed (exit {completed.returncode})"
                    + (f": {detail[-1200:]}" if detail else "")
                ),
                "startup_method": "interactive_scheduled_task",
            }
        os.replace(temporary, path)
        return {
            "ok": True,
            "processed": 1,
            "startup_method": "interactive_scheduled_task",
            "calculation_method": "excel_vbs_interactive_task",
        }
    finally:
        try:
            if temporary.exists():
                temporary.unlink()
        except OSError:
            pass


@contextlib.contextmanager
def _excel_automation_lock(*, timeout_sec: int) -> Iterator[None]:
    """Use the exact same lock domain and cleanup quarantine as the SDK."""
    with _load_verified_excel_runtime()._excel_host_lock(timeout_sec=timeout_sec):
        yield


def _load_verified_excel_runtime() -> Any:
    """Use the configured SDK's existing owned-Excel lifecycle, not a second one."""
    source_root = selected_scoring_source()
    if source_root is not None:
        path = source_root / "tableflow/processing/runtime/excel_recalculation.py"
        spec = importlib.util.spec_from_file_location("tableflow_scoring_excel_runtime", path)
        if spec is None or spec.loader is None:
            raise RuntimeError(f"Cannot load configured Excel runtime: {path}")
        runtime = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(runtime)
    else:
        from tableflow.processing.runtime import excel_recalculation as runtime
    if not hasattr(runtime, "_PrivateExcelOwnershipError"):
        raise RuntimeError(
            "Scoring requires the verified private Excel lifecycle. Configure "
            "TABLEFLOW_SCORER_SDK_SOURCE_ROOT to the validated SDK source."
        )
    return runtime


def _open_private_scoring_excel(
    win32_client: Any, executable: Path | None = None, *, owned_pid_file: Path | None = None,
) -> tuple[Any, list[int], str]:
    runtime = _load_verified_excel_runtime()
    requested = executable or runtime.find_microsoft_excel(
        os.getenv("TABLEFLOW_BENCH_EXCEL_EXE", "")
    )
    if requested is None:
        raise FileNotFoundError("Microsoft Excel is unavailable for official scoring")
    if owned_pid_file is not None:
        owned_pid_file.parent.mkdir(parents=True, exist_ok=True)
    app, method = runtime._open_excel_application(
        win32_client, Path(requested).resolve(), owned_pid_file=owned_pid_file,
    )
    pids = ([runtime._excel_process_id(app)] if owned_pid_file is None else
            json.loads(owned_pid_file.read_text(encoding="utf-8"))["pids"])
    return app, pids, method


def _open_excel_application(win32_client: Any) -> tuple[Any, str]:
    app, _pids, method = _open_private_scoring_excel(win32_client)
    return app, method


def _manifest_task_uids(path: Path) -> set[str] | None:
    if not path.is_file():
        return None
    manifest = json.loads(path.read_text(encoding="utf-8"))
    values = manifest.get("task_uids") if isinstance(manifest, dict) else None
    if not isinstance(values, list):
        return None
    selected = {str(value) for value in values if str(value)}
    return selected or None


def _assert_generation_ready_for_scoring(
    backend_root: Path,
    selected_uids: set[str] | None,
) -> None:
    if not selected_uids:
        raise RuntimeError("Cannot score without an explicit task manifest or selection")
    latest: dict[str, dict[str, Any]] = {}
    for row in read_records(backend_root / "records.jsonl"):
        uid = str(row.get("task_uid") or "")
        if uid:
            latest[uid] = row

    missing_records: list[str] = []
    interrupted: list[str] = []
    missing_artifacts: list[str] = []
    for uid in sorted(selected_uids):
        record = latest.get(uid)
        if record is None:
            missing_records.append(uid)
            continue
        status = str(record.get("status") or "")
        if status == "completed":
            category, separator, source_id = uid.partition("/")
            expected = (
                backend_root
                / "outputs"
                / category
                / f"{source_id}_output.xlsx"
            )
            if not separator or not expected.is_file():
                missing_artifacts.append(uid)
            continue
        if status == "agent_failure" and not record_provider_failure_reason(
            record,
            backend_root,
        ):
            # A valid episode that produced no scorable artifact is a paper-level
            # failure and is intentionally scored as zero by the official evaluator.
            continue
        interrupted.append(uid)

    if not (missing_records or interrupted or missing_artifacts):
        return
    details = []
    for label, values in (
        ("not_run", missing_records),
        ("interrupted", interrupted),
        ("lost_completed_artifact", missing_artifacts),
    ):
        if values:
            details.append(
                f"{label}={len(values)} ({', '.join(values[:3])}"
                + (", ..." if len(values) > 3 else "")
                + ")"
            )
    raise RuntimeError(
        "Generation is incomplete; provider/host interruptions must be rerun "
        "before paper scoring: " + "; ".join(details)
    )


def _load_official_evaluator(path: Path) -> Any:
    if not path.is_file():
        raise FileNotFoundError(f"Official evaluator not found: {path}")
    spec = importlib.util.spec_from_file_location(
        "spreadsheetbench2_official_evaluation",
        path,
    )
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load official evaluator: {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _summarize(scores: list[dict[str, Any]], missing: int) -> dict[str, Any]:
    count = len(scores)
    # Match SpreadsheetBench 2's official ``evaluation`` aggregate exactly:
    # missing outputs remain failures for exact accuracy, but are excluded from
    # the regression/modification cell-ratio averages.
    value_scores = [
        score
        for score in scores
        if "not exist" not in str(score.get("error_message") or "")
    ]
    return {
        "task_count": count,
        "missing_outputs": missing,
        "correct_tasks": sum(
            float(score.get("accuracy") or 0) == 1.0 for score in scores
        ),
        "accuracy": _mean(scores, "accuracy"),
        # The paper defines Modification over every applicable task.  The
        # released CLI separately excludes missing outputs from its aggregate;
        # retain that public-code value below and expose the paper denominator
        # explicitly so a failed artifact cannot improve the headline score.
        "modification": _mean(scores, "modification_accuracy"),
        "regression_accuracy": _mean(value_scores, "regression_accuracy"),
        "modification_accuracy": _mean(value_scores, "modification_accuracy"),
    }


def _mean(rows: list[dict[str, Any]], key: str) -> float:
    if not rows:
        return 0.0
    return round(sum(float(row.get(key) or 0) for row in rows) / len(rows), 4)


def _git_commit(root: Path) -> str | None:
    result = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=root,
        text=True,
        capture_output=True,
        timeout=30,
        check=False,
    )
    return result.stdout.strip() or None


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _write_json(path: Path, payload: object) -> None:
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, default=str) + "\n",
        encoding="utf-8",
    )
