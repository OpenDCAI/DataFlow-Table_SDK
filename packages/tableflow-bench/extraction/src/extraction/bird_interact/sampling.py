"""Deterministic, stratified BIRD task sampling without committing dataset data."""

from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from pathlib import Path
from typing import Iterable

from .models import BirdMode, BirdTask, SampleManifest


_WRITE_REQUEST_PATTERN = re.compile(
    r"\b(?:add|alter|boost|clean|create|define|delete|develop|drop|"
    r"improve|insert|mark|modify|remove|rename|set|switch|truncate|update)\b",
    re.IGNORECASE,
)

_PROGRAMMING_REQUEST_PATTERN = re.compile(
    r"\b(?:function|procedure|trigger)\b.*\b(?:calculate\w*|compute\w*|handle\w*|implement\w*|return\w*)\b|"
    r"\b(?:create|define|develop|implement|write)\s+(?:an?\s+)?"
    r"(?:function|procedure|trigger|table|view|index)\b",
    re.IGNORECASE,
)


def load_tasks(data_path: str | Path) -> list[BirdTask]:
    """Load a local BIRD JSONL file; the file itself remains gitignored."""
    path = Path(data_path)
    tasks: list[BirdTask] = []
    with path.open(encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            try:
                tasks.append(BirdTask.from_mapping(json.loads(line)))
            except (json.JSONDecodeError, ValueError) as exc:
                raise ValueError(f"Invalid BIRD task at {path}:{line_number}: {exc}") from exc
    if not tasks:
        raise ValueError(f"No BIRD tasks found in {path}")
    return tasks


def _stable_key(seed: int, task: BirdTask) -> str:
    return hashlib.sha256(f"{seed}:{task.instance_id}".encode()).hexdigest()


def _stratum(task: BirdTask) -> str:
    # Preserve both DB coverage and phase-two coverage without using gold fields.
    return f"{task.selected_database}|follow_up={str(task.has_follow_up).lower()}"


def _allocate_quotas(groups: dict[str, list[BirdTask]], count: int) -> dict[str, int]:
    total = sum(len(tasks) for tasks in groups.values())
    if count > total:
        raise ValueError(f"Requested {count} tasks but dataset has only {total}.")

    quotas = {name: (count * len(tasks)) // total for name, tasks in groups.items()}
    remaining = count - sum(quotas.values())
    remainders = sorted(
        groups,
        key=lambda name: ((count * len(groups[name])) % total, name),
        reverse=True,
    )
    for name in remainders:
        if not remaining:
            break
        if quotas[name] < len(groups[name]):
            quotas[name] += 1
            remaining -= 1
    return quotas


def select_tasks(tasks: Iterable[BirdTask], *, count: int, seed: int) -> list[BirdTask]:
    """Select an exact-size sample stratified by DB and follow-up availability."""
    groups: dict[str, list[BirdTask]] = defaultdict(list)
    for task in tasks:
        groups[_stratum(task)].append(task)
    quotas = _allocate_quotas(groups, count)
    selected: list[BirdTask] = []
    for name, candidates in sorted(groups.items()):
        selected.extend(sorted(candidates, key=lambda task: _stable_key(seed, task))[: quotas[name]])
    return sorted(selected, key=lambda task: task.instance_id)


def is_read_only_request(task: BirdTask) -> bool:
    """Classify a public task by its natural-language write intent.

    This deliberately uses task text only. A read-only Extraction product must
    not be scored against tasks that explicitly request data or schema changes.
    """

    query = task.amb_user_query
    return not bool(
        _WRITE_REQUEST_PATTERN.search(query)
        or _PROGRAMMING_REQUEST_PATTERN.search(query)
    )


def select_oneshot_readonly_tasks(
    tasks: Iterable[BirdTask],
    *,
    count: int,
    seed: int,
) -> list[BirdTask]:
    """Select short public read requests while preserving database coverage.

    Question length is a transparent public proxy for a basic diagnostic. It
    is not a quality label and never accesses controlled solution fields.
    """

    candidates = [task for task in tasks if is_read_only_request(task)]
    groups: dict[str, list[BirdTask]] = defaultdict(list)
    for task in candidates:
        groups[task.selected_database].append(task)
    if count > len(candidates):
        raise ValueError(f"Requested {count} read-only tasks, but only {len(candidates)} are available.")
    selected: list[BirdTask] = []
    # First cover as many databases as the requested count allows.
    ranked_groups = sorted(
        groups.items(),
        key=lambda item: min(
            (len(task.amb_user_query), _stable_key(seed, task))
            for task in item[1]
        ),
    )
    for _database, members in ranked_groups:
        if len(selected) >= count:
            break
        selected.append(
            min(
                members,
                key=lambda task: (len(task.amb_user_query), _stable_key(seed, task)),
            )
        )
    if len(selected) < count:
        selected_ids = {task.instance_id for task in selected}
        remaining = [task for task in candidates if task.instance_id not in selected_ids]
        selected.extend(
            sorted(
                remaining,
                key=lambda task: (len(task.amb_user_query), _stable_key(seed, task)),
            )[: count - len(selected)]
        )
    return sorted(selected, key=lambda task: task.instance_id)


def dataset_sha256(data_path: str | Path) -> str:
    digest = hashlib.sha256()
    with Path(data_path).open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def create_sample_manifest(
    data_path: str | Path,
    *,
    mode: BirdMode,
    count: int = 150,
    seed: int = 20260810,
) -> SampleManifest:
    tasks = load_tasks(data_path)
    selected = select_tasks(tasks, count=count, seed=seed)
    strata: dict[str, int] = defaultdict(int)
    for task in selected:
        strata[_stratum(task)] += 1
    return SampleManifest(
        benchmark="BIRD-INTERACT",
        mode=mode,
        seed=seed,
        requested_count=count,
        dataset_sha256=dataset_sha256(data_path),
        task_ids=[task.instance_id for task in selected],
        strata=dict(sorted(strata.items())),
    )


def create_oneshot_readonly_manifest(
    data_path: str | Path,
    *,
    count: int = 12,
    seed: int = 20260810,
) -> SampleManifest:
    tasks = select_oneshot_readonly_tasks(
        load_tasks(data_path), count=count, seed=seed
    )
    strata: dict[str, int] = defaultdict(int)
    for task in tasks:
        strata[task.selected_database] += 1
    return SampleManifest(
        benchmark="BIRD-INTERACT-ONESHOT-READONLY",
        mode="c-interact",
        seed=seed,
        requested_count=count,
        dataset_sha256=dataset_sha256(data_path),
        task_ids=[task.instance_id for task in tasks],
        strata=dict(sorted(strata.items())),
    )


def write_manifest(manifest: SampleManifest, output_path: str | Path) -> None:
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(manifest.to_dict(), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
