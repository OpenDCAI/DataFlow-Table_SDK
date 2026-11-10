"""Resumable execution of deterministic BIRD-INTERACT manifests."""

from __future__ import annotations

import json
import os
import uuid
from pathlib import Path
from typing import Any, Sequence

from .models import BirdMode, BirdRunRecord
from .runner import BirdActionAgent, BirdRunner
from .sampling import dataset_sha256, load_tasks


def run_manifest(
    *,
    data_path: str | Path,
    manifest_data_path: str | Path | None,
    manifest_path: str | Path,
    output_path: str | Path,
    mode: BirdMode,
    agent: BirdActionAgent,
    runner: BirdRunner,
    resume: bool = False,
    limit: int | None = None,
    task_ids: Sequence[str] | None = None,
    run_id: str | None = None,
    require_usage: bool = True,
) -> list[BirdRunRecord]:
    manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    if manifest.get("mode") != mode:
        raise ValueError(
            f"Manifest mode {manifest.get('mode')!r} does not match {mode!r}."
        )
    scoring_sha = dataset_sha256(data_path)
    sampling_path = manifest_data_path or data_path
    sampling_sha = dataset_sha256(sampling_path)
    if str(manifest.get("dataset_sha256") or "") != sampling_sha:
        raise ValueError("Dataset SHA-256 does not match the locked manifest.")

    tasks_by_id = {task.instance_id: task for task in load_tasks(data_path)}
    selected_ids = [str(value) for value in (manifest.get("task_ids") or [])]
    missing = [task_id for task_id in selected_ids if task_id not in tasks_by_id]
    if missing:
        raise ValueError(f"Manifest task IDs are absent from the dataset: {missing[:5]}")
    if task_ids:
        requested = {str(task_id) for task_id in task_ids if str(task_id).strip()}
        unknown = sorted(requested.difference(selected_ids))
        if unknown:
            raise ValueError(
                "Requested task IDs are not present in the locked manifest: "
                f"{unknown[:5]}"
            )
        # Preserve locked-manifest order instead of allowing callers to choose
        # a favorable execution order for one backend.
        selected_ids = [task_id for task_id in selected_ids if task_id in requested]
    if limit is not None:
        selected_ids = selected_ids[: max(0, limit)]

    output = Path(output_path)
    output.parent.mkdir(parents=True, exist_ok=True)
    completed = _completed_task_ids(output) if resume else set()
    if output.exists() and not resume:
        raise FileExistsError(
            f"Result file already exists: {output}. Use --resume or a new run ID."
        )

    resolved_run_id = run_id or uuid.uuid4().hex
    runtime_metadata = getattr(agent, "runtime_metadata", None)
    if isinstance(runtime_metadata, dict):
        runtime_metadata.update(
            {
                "run_id": resolved_run_id,
                "dataset_sha256": scoring_sha,
                "sampling_dataset_sha256": sampling_sha,
                "manifest": Path(manifest_path).name,
                "user_simulator_usage_source": "unavailable_from_official_service",
            }
        )

    records: list[BirdRunRecord] = []
    for task_id in selected_ids:
        if task_id in completed:
            continue
        record = runner.run(task=tasks_by_id[task_id], mode=mode, agent=agent)
        record.metadata.update(
            {
                "run_id": resolved_run_id,
                "dataset_sha256": scoring_sha,
                "sampling_dataset_sha256": sampling_sha,
                "manifest": Path(manifest_path).name,
            }
        )
        if (
            require_usage
            and record.error_class is None
            and record.input_tokens + record.output_tokens <= 0
        ):
            record.error_class = "usage_unavailable"
            record.error = "Backend did not expose attributable token usage."
        _append_record(output, record)
        records.append(record)
    return records


def _completed_task_ids(path: Path) -> set[str]:
    if not path.exists():
        return set()
    completed: set[str] = set()
    # utf-8-sig also accepts ordinary UTF-8 and recovers files created by
    # Windows PowerShell 5.1, which prefixes UTF-8 with a BOM.
    with path.open(encoding="utf-8-sig") as handle:
        for line in handle:
            if not line.strip():
                continue
            payload = json.loads(line)
            # These outcomes do not represent a completed benchmark attempt.
            # Keep this set aligned with the resumable PowerShell runner so a
            # recovered provider/usage path actually executes the task again.
            if payload.get("error_class") not in {
                "cleanup_failure",
                "infra_failure",
                "quota_exhausted",
                "usage_unavailable",
            }:
                completed.add(str(payload.get("task_id") or ""))
    return completed


def _append_record(path: Path, record: BirdRunRecord) -> None:
    with path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(record.to_dict(), ensure_ascii=False, default=str))
        handle.write("\n")
        handle.flush()
        # A formal run may be interrupted by an OS shutdown.  Make each
        # task-level JSONL checkpoint durable before starting the next task.
        os.fsync(handle.fileno())
