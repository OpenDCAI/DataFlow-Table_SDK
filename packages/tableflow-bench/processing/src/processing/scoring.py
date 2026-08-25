from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from .contracts import NON_VISUAL_CATEGORIES
from .dataset import resolve_data_root
from .runner import read_records, record_provider_failure_reason


OFFICIAL_VISUAL_MODEL = "glm-4.6v"
OFFICIAL_VISUAL_BASE_URL = "https://open.bigmodel.cn/api/paas/v4"


def score_backend(
    *,
    data_root: str | Path,
    official_repo: str | Path,
    run_root: str | Path,
    backend: str,
    workers: int = 4,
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

    outputs = sorted(
        path
        for category in NON_VISUAL_CATEGORIES
        for path in (backend_root / "outputs" / category).glob("*_output.xlsx")
    )
    cache_refresh = refresh_with_excel(outputs)
    _write_json(score_dir / "formula_cache.json", cache_refresh)
    if not cache_refresh["ok"]:
        raise RuntimeError(
            "Formula cache refresh failed; value-based official scoring was not run: "
            + str(cache_refresh.get("error") or cache_refresh.get("failures"))
        )

    category_results: dict[str, Any] = {}
    category_evaluators: dict[str, Any] = {}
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
        output_dir = backend_root / "outputs" / category
        if dataset and len(dataset) == len(full_dataset):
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
                    str(category_root),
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
        backend_root=backend_root,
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
        "categories": category_results,
        "category_evaluators": category_evaluators,
        "overall_non_visual": _summarize(
            flat_scores,
            sum(item["missing_outputs"] for item in category_results.values()),
        ),
        "visualization": visualization,
        "scores": flat_scores,
    }
    _write_json(score_dir / "official_non_visual.json", report)
    return report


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
    backend_root: Path,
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
        str(backend_root / "outputs" / "Visualization"),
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


def refresh_with_excel(paths: list[Path]) -> dict[str, Any]:
    if not paths:
        return {"ok": True, "processed": 0, "failures": []}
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
        excel = win32com.client.DispatchEx("Excel.Application")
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
    return {"ok": not failures, "processed": processed, "failures": failures}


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
