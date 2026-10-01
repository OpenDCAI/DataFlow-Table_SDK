"""Deterministic Spider 2.0-Lite manifests without committing benchmark data."""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from pathlib import Path
from typing import Iterable

from .models import SpiderDialect, SpiderManifest, SpiderTask


def dataset_sha256(data_path: str | Path) -> str:
    digest = hashlib.sha256()
    with Path(data_path).open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def load_tasks(data_path: str | Path) -> list[SpiderTask]:
    path = Path(data_path)
    tasks: list[SpiderTask] = []
    with path.open(encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            try:
                tasks.append(SpiderTask.from_mapping(json.loads(line)))
            except (json.JSONDecodeError, ValueError) as exc:
                raise ValueError(f"Invalid Spider task at {path}:{line_number}: {exc}") from exc
    if not tasks:
        raise ValueError(f"No Spider tasks found in {path}")
    return tasks


def create_manifest(
    tasks: Iterable[SpiderTask], *, count: int, seed: int, dataset_path: str | Path
) -> SpiderManifest:
    rows = list(tasks)
    if count < 1 or count > len(rows):
        raise ValueError(f"Requested {count} tasks but dataset has {len(rows)}.")
    # Selecting all Lite tasks still stores an explicit sorted order.  The seed
    # remains recorded for future sampled studies and report reproducibility.
    ordered = sorted(
        rows,
        key=lambda task: hashlib.sha256(f"{seed}:{task.instance_id}".encode()).hexdigest(),
    )[:count]
    strata = Counter(task.dialect for task in ordered)
    return SpiderManifest(
        benchmark="Spider 2.0-Lite",
        seed=seed,
        requested_count=count,
        dataset_sha256=dataset_sha256(dataset_path),
        task_ids=[task.instance_id for task in ordered],
        strata=dict(sorted(strata.items())),
    )


def create_filtered_manifest(
    tasks: Iterable[SpiderTask],
    *,
    dialects: Iterable[SpiderDialect],
    count: int | None,
    seed: int,
    dataset_path: str | Path,
    stratum_counts: dict[SpiderDialect, int] | None = None,
) -> SpiderManifest:
    """Create a deterministic dialect subset without inspecting task answers.

    ``stratum_counts`` is useful for a small cost probe: each public dialect is
    represented deliberately, while the selection inside a dialect remains
    seed-determined.  The full non-Snowflake manifest simply omits it.
    """

    allowed = set(dialects)
    if not allowed:
        raise ValueError("At least one Spider dialect must be selected.")
    ordered = sorted(
        (task for task in tasks if task.dialect in allowed),
        key=lambda task: hashlib.sha256(f"{seed}:{task.instance_id}".encode()).hexdigest(),
    )
    if stratum_counts:
        if count is not None and count != sum(stratum_counts.values()):
            raise ValueError("count must equal the requested total stratum count.")
        selected: list[SpiderTask] = []
        for dialect, requested in sorted(stratum_counts.items()):
            if dialect not in allowed or requested < 1:
                raise ValueError(f"Invalid requested count for dialect {dialect!r}.")
            choices = [task for task in ordered if task.dialect == dialect]
            if requested > len(choices):
                raise ValueError(f"Requested {requested} {dialect} tasks but only {len(choices)} exist.")
            selected.extend(choices[:requested])
        selected.sort(key=lambda task: hashlib.sha256(f"{seed}:{task.instance_id}".encode()).hexdigest())
    else:
        requested = len(ordered) if count is None else count
        if requested < 1 or requested > len(ordered):
            raise ValueError(f"Requested {requested} tasks but selected subset has {len(ordered)}.")
        selected = ordered[:requested]
    strata = Counter(task.dialect for task in selected)
    return SpiderManifest(
        benchmark="Spider 2.0-Lite",
        seed=seed,
        requested_count=len(selected),
        dataset_sha256=dataset_sha256(dataset_path),
        task_ids=[task.instance_id for task in selected],
        strata=dict(sorted(strata.items())),
    )


def write_manifest(manifest: SpiderManifest, output_path: str | Path) -> None:
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(manifest.to_dict(), indent=2) + "\n", encoding="utf-8")
