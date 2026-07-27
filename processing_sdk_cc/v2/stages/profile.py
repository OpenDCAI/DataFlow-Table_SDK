"""Public-input profiling stage."""

from __future__ import annotations

import copy
import hashlib
from pathlib import Path
from typing import Iterable

from processing_sdk_cc.internal.entry import ProcessingTask
from processing_sdk_cc.internal.runtime.public_profile import build_public_profile
from processing_sdk_cc.v2.contracts import ProfileStageResult


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def build_workspace_manifest(input_paths: Iterable[Path]) -> tuple[dict[str, object], ...]:
    """Build the minimal public manifest used by deterministic planning."""

    manifest: list[dict[str, object]] = []
    for index, raw_path in enumerate(input_paths, start=1):
        path = Path(raw_path).expanduser().resolve()
        if not path.is_file():
            raise FileNotFoundError(f"processing input does not exist: {path}")
        manifest.append(
            {
                "input_index": index,
                "input_id": f"input{index}",
                "local_name": path.name,
                "workspace_path": str(path),
                "suffix": path.suffix.casefold(),
                "sha256": _sha256(path),
                "size_bytes": path.stat().st_size,
            }
        )
    if not manifest:
        raise ValueError("at least one public input file is required")
    return tuple(manifest)


def build_profile_stage(task: ProcessingTask) -> ProfileStageResult:
    """Profile only public inputs; score metadata is intentionally ignored."""

    if not str(task.task_objective or "").strip():
        raise ValueError("task_objective must not be empty")
    manifest = build_workspace_manifest(task.input_paths)
    if task.data_profiling:
        public_profile = copy.deepcopy(task.data_profiling)
        profile_source = "caller_supplied_public_profile"
    else:
        public_profile = build_public_profile(
            list(manifest),
            task_objective=task.task_objective,
        )
        profile_source = "computed_from_public_inputs"
    return ProfileStageResult(
        workspace_manifest=manifest,
        public_profile=public_profile,
        profile_source=profile_source,
    )
