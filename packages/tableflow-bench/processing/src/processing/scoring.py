from __future__ import annotations

import hashlib
import importlib.util
import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any


NON_VISUAL_CATEGORIES = ("Debugging", "Financial_Model", "Template")


def score_official_non_visual(
    *,
    dataset_root: str | Path,
    official_repo: str | Path,
    run_root: str | Path,
    backend: str,
    workers: int = 4,
    recalculate: bool = False,
    task_uids: set[str] | None = None,
) -> dict[str, Any]:
    dataset_root = Path(dataset_root).expanduser().resolve()
    official_repo = Path(official_repo).expanduser().resolve()
    backend_root = Path(run_root).expanduser().resolve() / backend
    selected_uids = task_uids or _manifest_task_uids(backend_root / "run_manifest.json")
    evaluator_path = official_repo / "evaluation" / "evaluation.py"
    evaluator = _load_evaluator(evaluator_path)
    recalculation = None
    if recalculate:
        outputs = list((backend_root / "output_excel").glob("*/*_output.xlsx"))
        recalculation = recalculate_with_excel(outputs)

    category_reports: dict[str, Any] = {}
    all_scores: list[dict[str, Any]] = []
    for category in NON_VISUAL_CATEGORIES:
        category_root = dataset_root / category
        rows = json.loads((category_root / "dataset.json").read_text(encoding="utf-8-sig"))
        if selected_uids:
            rows = [row for row in rows if f"{category}/{row.get('id')}" in selected_uids]
        output_dir = backend_root / "output_excel" / category

        def score_row(row: dict[str, Any]) -> tuple[dict[str, Any], bool]:
            return evaluator.process_single_item(row, str(category_root), str(output_dir), {}, category)

        with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            scored = list(pool.map(score_row, rows))
        scores = [item for item, _ in scored]
        missing = sum(1 for _, is_missing in scored if is_missing)
        all_scores.extend({"category": category, **item} for item in scores)
        category_reports[category] = _score_summary(scores, missing)

    report = {
        "schema_version": "tableflow.spreadsheetbench2.official-score.v1",
        "backend": backend,
        "official_evaluator": {
            "path": str(evaluator_path),
            "sha256": _sha256(evaluator_path),
            "git_commit": _git_commit(official_repo),
        },
        "metric": "official exact task accuracy with regression/modification cell scores",
        "visualization": {
            "task_count": 24,
            "status": "unscored_requires_official_vlm_checklist_evaluator",
        },
        "recalculation": recalculation,
        "categories": category_reports,
        "overall_non_visual": _score_summary(all_scores, sum(v["missing_outputs"] for v in category_reports.values())),
        "scores": all_scores,
    }
    score_path = backend_root / "scores" / "official_non_visual.json"
    score_path.parent.mkdir(parents=True, exist_ok=True)
    score_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return report


def _manifest_task_uids(path: Path) -> set[str] | None:
    if not path.is_file():
        return None
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict) or not isinstance(value.get("task_uids"), list):
        return None
    result = {str(item) for item in value["task_uids"] if str(item)}
    return result or None


def recalculate_with_excel(paths: list[Path]) -> dict[str, Any]:
    """Refresh cached formula values with desktop Excel without changing the scorer."""

    try:
        import win32com.client  # type: ignore[import-untyped]
    except ImportError as exc:
        return {"ok": False, "error": f"pywin32 unavailable: {exc}", "processed": 0, "failures": []}
    excel = win32com.client.DispatchEx("Excel.Application")
    excel.Visible = False
    excel.DisplayAlerts = False
    processed = 0
    failures: list[dict[str, str]] = []
    try:
        for path in paths:
            workbook = None
            try:
                workbook = excel.Workbooks.Open(str(path.resolve()), UpdateLinks=0, ReadOnly=False)
                excel.CalculateFullRebuild()
                workbook.Save()
                processed += 1
            except Exception as exc:
                failures.append({"path": str(path), "error": f"{type(exc).__name__}: {exc}"})
            finally:
                if workbook is not None:
                    workbook.Close(SaveChanges=False)
    finally:
        excel.Quit()
    return {"ok": not failures, "processed": processed, "failures": failures}


def _load_evaluator(path: Path) -> Any:
    if not path.is_file():
        raise FileNotFoundError(f"Official evaluator not found: {path}")
    spec = importlib.util.spec_from_file_location("spreadsheetbench2_official_evaluation", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load official evaluator: {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _score_summary(scores: list[dict[str, Any]], missing: int) -> dict[str, Any]:
    count = len(scores)
    return {
        "task_count": count,
        "missing_outputs": missing,
        "correct_tasks": sum(1 for row in scores if float(row.get("accuracy") or 0) == 1.0),
        "accuracy": round(sum(float(row.get("accuracy") or 0) for row in scores) / count, 4) if count else 0.0,
        "regression_accuracy": round(
            sum(float(row.get("regression_accuracy") or 0) for row in scores) / count, 4
        ) if count else 0.0,
        "modification_accuracy": round(
            sum(float(row.get("modification_accuracy") or 0) for row in scores) / count, 4
        ) if count else 0.0,
    }


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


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
