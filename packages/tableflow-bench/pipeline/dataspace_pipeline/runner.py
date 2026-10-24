"""Batch runner: orchestrate one system over the sampled tasks with retries."""

from __future__ import annotations

import json
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from .config import (
    BATCH_CONCURRENCY,
    INFRA_RETRY_BACKOFF_SEC,
    MAX_INFRA_RETRIES,
)
from .harness.base import HarnessResult, InfraFailure
from .metrics import summarize_results
from .task_sampling import TaskPaths


def _record_path(run_root: Path, system: str, task_id: str) -> Path:
    return run_root / system / "records" / f"{task_id}.json"


def _prediction_slot(run_root: Path, system: str, task_id: str) -> Path:
    d = run_root / system / "predictions" / task_id
    d.mkdir(parents=True, exist_ok=True)
    return d / "prediction.csv"


def run_system(
    harness,
    tasks: list[TaskPaths],
    run_root: Path,
    *,
    concurrency: int = BATCH_CONCURRENCY,
) -> list[HarnessResult]:
    """Run one system over all tasks. Infra failures are retried; task-level
    outcomes (including timeouts and empty predictions) are final."""

    work_root = run_root / harness.system / "work"
    work_root.mkdir(parents=True, exist_ok=True)

    def one(task: TaskPaths) -> HarnessResult:
        record_file = _record_path(run_root, harness.system, task.task_id)
        if record_file.is_file():
            # Resume: a finalized task is never re-run.
            data = json.loads(record_file.read_text(encoding="utf-8"))
            return HarnessResult(**{
                k: data[k] for k in (
                    "task_id", "system", "ok", "prediction_csv", "error",
                    "productive_time_sec", "retry_time_sec", "wall_time_sec",
                    "usage", "infra_retries", "details",
                ) if k in data
            })

        result: HarnessResult | None = None
        retries = 0
        last_infra = ""
        while retries <= MAX_INFRA_RETRIES:
            try:
                result = harness.run(task, work_root)
                break
            except InfraFailure as exc:
                retries += 1
                last_infra = str(exc)
                if retries > MAX_INFRA_RETRIES:
                    break
                time.sleep(INFRA_RETRY_BACKOFF_SEC * retries)
        if result is None:
            result = HarnessResult(
                task_id=task.task_id,
                system=harness.system,
                ok=False,
                error=f"infra exhausted after {retries} retries: {last_infra[:400]}",
                infra_retries=retries,
            )
        else:
            result.infra_retries = retries

        # Persist the prediction in the evaluator layout.
        if result.ok and result.prediction_csv:
            import shutil

            dest = _prediction_slot(run_root, harness.system, task.task_id)
            shutil.copyfile(result.prediction_csv, dest)
            result.prediction_csv = str(dest)

        record_file.parent.mkdir(parents=True, exist_ok=True)
        record_file.write_text(json.dumps(result.__dict__, ensure_ascii=False, indent=2), encoding="utf-8")
        return result

    def _effective_concurrency() -> int:
        # Codex bills via its own per-process "tokens used" report, which is
        # concurrency-safe; the ledger delta is kept only as a cross-check.
        return concurrency

    results: list[HarnessResult] = []
    with ThreadPoolExecutor(max_workers=_effective_concurrency()) as pool:
        futures = {pool.submit(one, t): t for t in tasks}
        for fut in as_completed(futures):
            task = futures[fut]
            try:
                res = fut.result()
            except Exception as exc:  # unexpected: record as failed task
                res = HarnessResult(
                    task_id=task.task_id, system=harness.system, ok=False,
                    error=f"harness crash: {exc!r}",
                )
            results.append(res)
            print(
                f"[{harness.system}] {res.task_id}: ok={res.ok} "
                f"time={res.productive_time_sec:.0f}s retries={res.infra_retries}",
                flush=True,
            )
    results.sort(key=lambda r: r.task_id)
    return results


def write_system_summary(run_root: Path, system: str, results: list[HarnessResult]) -> dict:
    summary = summarize_results(results)
    path = run_root / system / "summary.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    return summary
