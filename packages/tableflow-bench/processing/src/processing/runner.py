from __future__ import annotations

import json
import os
import shutil
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

from .adapters import BackendAdapter, make_adapter
from .dataset import (
    SpreadsheetBenchTask,
    manifest_digest,
    safe_component,
    stage_public_workspace,
)
from .models import RunRecord


SCHEMA_VERSION = "tableflow.spreadsheetbench2.run-record.v1"


def run_benchmark(
    tasks: Iterable[SpreadsheetBenchTask],
    *,
    backend: str,
    model: str,
    base_url: str,
    api_key: str,
    output_root: str | Path,
    workers: int = 10,
    timeout_sec: int = 1800,
    max_infra_attempts: int = 10,
    resume: bool = True,
    transport_metadata: dict[str, object] | None = None,
) -> dict[str, object]:
    task_list = list(tasks)
    root = Path(output_root).expanduser().resolve() / backend
    root.mkdir(parents=True, exist_ok=True)
    results_path = root / "results.jsonl"
    terminal = _terminal_tasks(results_path) if resume else set()
    pending = [task for task in task_list if task.uid not in terminal]
    adapter = make_adapter(
        backend,
        model=model,
        base_url=base_url,
        api_key=api_key,
        timeout_sec=timeout_sec,
    )
    manifest = {
        "schema_version": "tableflow.spreadsheetbench2.run-manifest.v1",
        "created_at": _now(),
        "backend": backend,
        "model": model,
        "base_url": base_url,
        "task_count": len(task_list),
        "task_uids": [task.uid for task in task_list],
        "dataset_public_digest": manifest_digest(task_list),
        "workers": workers,
        "timeout_sec": timeout_sec,
        "max_infra_attempts": max_infra_attempts,
        "resume": resume,
        "api_key_source": _api_key_source(),
        "transport": transport_metadata or {"stream_bridge": False},
        "oracle_visible_to_runtime": False,
        "runtime_policy": {
            "script_replay_enabled": False,
            "public_finalizer_mode": "off",
            "gold_runtime_repair": False,
            "agent_failure_resampling": False,
        },
    }
    _write_json(root / "run_manifest.json", manifest)

    # [SPEEDUP-BENCH-1] Task isolation lets generation saturate the provider while
    # the parent process remains the sole JSONL writer, keeping resume state valid.
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futures = {
            pool.submit(
                _run_task_with_retries,
                task,
                adapter=adapter,
                root=root,
                model=model,
                max_infra_attempts=max_infra_attempts,
            ): task.uid
            for task in pending
        }
        for future in as_completed(futures):
            records = future.result()
            with results_path.open("a", encoding="utf-8") as handle:
                for record in records:
                    handle.write(json.dumps(record.to_dict(), ensure_ascii=False, default=str) + "\n")
                handle.flush()

    records = read_records(results_path)
    latest = _latest_by_task(records)
    summary = {
        "schema_version": "tableflow.spreadsheetbench2.run-summary.v1",
        "backend": backend,
        "model": model,
        "task_count": len(task_list),
        "terminal_task_count": len(latest),
        "status_counts": dict(Counter(row["status"] for row in latest.values())),
        "attempt_count": len(records),
        "total_latency_sec": round(sum(float(row.get("latency_sec") or 0) for row in records), 3),
        "finished_at": _now(),
    }
    _write_json(root / "summary.json", summary)
    return summary


def read_records(path: Path) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                value = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(value, dict):
                rows.append(value)
    seen = {_record_key(row) for row in rows}
    trajectory_root = path.parent / "trajectories"
    if trajectory_root.is_dir():
        for record_path in sorted(trajectory_root.glob("*/*/attempt_*/record.json")):
            try:
                value = json.loads(record_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(value, dict) or _record_key(value) in seen:
                continue
            rows.append(value)
            seen.add(_record_key(value))
    rows.sort(key=lambda row: (str(row.get("started_at") or ""), int(row.get("attempt") or 0)))
    return rows


def _record_key(row: dict[str, object]) -> tuple[str, int]:
    return str(row.get("task_uid") or ""), int(row.get("attempt") or 0)


def _run_task_with_retries(
    task: SpreadsheetBenchTask,
    *,
    adapter: BackendAdapter,
    root: Path,
    model: str,
    max_infra_attempts: int,
) -> list[RunRecord]:
    records: list[RunRecord] = []
    task_root = root / "trajectories" / task.category / safe_component(task.source_id)
    final_output = root / "output_excel" / task.category / f"{task.source_id}_output.xlsx"
    for attempt in range(1, max(1, max_infra_attempts) + 1):
        attempt_root = task_root / f"attempt_{attempt:02d}"
        if attempt_root.exists():
            shutil.rmtree(attempt_root)
        workspace = stage_public_workspace(task, attempt_root / "workspace")
        trace_dir = attempt_root / "trace"
        trace_dir.mkdir(parents=True)
        started = _now()
        result = adapter.run(task, workspace, trace_dir)
        finished = _now()
        output_path: str | None = None
        if result.status == "completed" and result.output_path:
            final_output.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(result.output_path, final_output)
            output_path = str(final_output)
        record = RunRecord(
            schema_version=SCHEMA_VERSION,
            backend=adapter.name,
            model=model,
            task_uid=task.uid,
            category=task.category,
            source_id=task.source_id,
            attempt=attempt,
            status=result.status,
            retryable=result.retryable,
            latency_sec=round(result.latency_sec, 3),
            output_path=output_path,
            usage=result.usage,
            error=result.error,
            exit_code=result.exit_code,
            started_at=started,
            finished_at=finished,
            metadata=result.metadata,
        )
        _write_json(attempt_root / "record.json", record.to_dict())
        records.append(record)
        if result.status != "infra_failure" or not result.retryable:
            break
    return records


def _terminal_tasks(path: Path) -> set[str]:
    latest = _latest_by_task(read_records(path))
    return {
        uid
        for uid, row in latest.items()
        if row.get("status") in {"completed", "agent_failure"}
    }


def _latest_by_task(rows: list[dict[str, object]]) -> dict[str, dict[str, object]]:
    latest: dict[str, dict[str, object]] = {}
    for row in rows:
        uid = str(row.get("task_uid") or "")
        if uid:
            latest[uid] = row
    return latest


def _api_key_source() -> str:
    for name in ("TABLEFLOW_BENCH_API_KEY", "DF_LAB_API_KEY", "DF_API_KEY", "ANTHROPIC_API_KEY"):
        if os.getenv(name):
            return name
    return "explicit_cli_argument"


def _write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(value, ensure_ascii=False, indent=2, default=str) + "\n",
        encoding="utf-8",
    )
    temporary.replace(path)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()
