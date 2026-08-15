"""Dataset and sampling helpers for the standalone VisEval benchmark."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Iterable


def load_viseval(root: str | Path, split: str = "all") -> list[dict[str, Any]]:
    root = Path(root) / "visEval_dataset"
    filename = {"all": "visEval.json", "single": "visEval_single.json", "multiple": "visEval_multiple.json"}.get(split)
    if filename is None:
        raise ValueError("split must be all, single, or multiple")
    payload = json.loads((root / filename).read_text(encoding="utf-8"))
    split_by_id: dict[str, str] = {}
    if split == "all":
        # The release stores the single/multiple partition in separate JSON
        # files; the merged file does not carry that metadata per task.
        for partition in ("single", "multiple"):
            partition_payload = json.loads((root / f"visEval_{partition}.json").read_text(encoding="utf-8"))
            split_by_id.update({str(task_id): partition for task_id in partition_payload})
    else:
        split_by_id = {str(task_id): split for task_id in payload}
    return [
        {"task_id": str(task_id), "_viseval_split": split_by_id.get(str(task_id), split), **task}
        for task_id, task in sorted(payload.items(), key=lambda item: str(item[0]))
    ]


def stable_key(row: dict[str, Any], seed: int) -> str:
    payload = json.dumps(row, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(f"{seed}:{payload}".encode("utf-8")).hexdigest()


def deterministic_sample(rows: Iterable[dict[str, Any]], size: int, seed: int = 20260813) -> list[dict[str, Any]]:
    if size < 1:
        raise ValueError("sample size must be positive")
    return sorted(rows, key=lambda row: stable_key(row, seed))[:size]


def stratified_sample(rows: Iterable[dict[str, Any]], size: int = 300, seed: int = 20260813) -> list[dict[str, Any]]:
    """Prefer equal single/multiple coverage; fall back deterministically."""
    rows = list(rows)
    if size == 1:
        return deterministic_sample(rows, size, seed)
    singles = [row for row in rows if _is_multi(row) is False]
    multiples = [row for row in rows if _is_multi(row) is True]
    target_single = size // 2
    target_multiple = size - target_single
    if len(singles) < target_single or len(multiples) < target_multiple:
        return deterministic_sample(rows, size, seed)
    selected = deterministic_sample(singles, target_single, seed)
    selected += deterministic_sample(multiples, target_multiple, seed + 1)
    return sorted(selected, key=lambda row: stable_key(row, seed + 2))


def _is_multi(row: dict[str, Any]) -> bool:
    partition = row.get("_viseval_split")
    if partition in {"single", "multiple"}:
        return partition == "multiple"
    value = row.get("multi_table", row.get("multiple", row.get("is_multi_table")))
    if isinstance(value, bool):
        return value
    for key in ("table_names", "tables", "data_sources", "files"):
        value = row.get(key)
        if isinstance(value, (list, tuple, dict)):
            return len(value) > 1
    return "multiple" in str(row.get("type", "")).lower() or "multi" in str(row.get("split", "")).lower()


def validate_downloads(visualization_data: str | Path) -> dict[str, int]:
    root = Path(visualization_data) / "raw" / "viseval_dataset"
    counts = {split: len(load_viseval(root, split)) for split in ("all", "single", "multiple")}
    if counts != {"all": 1150, "single": 688, "multiple": 462}:
        raise ValueError(f"unexpected VisEval task counts: {counts}")
    return counts
