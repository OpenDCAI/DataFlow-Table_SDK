from __future__ import annotations

import hashlib
import json
import re
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable


CATEGORIES = ("Debugging", "Financial_Model", "Template", "Visualization")


class DatasetLayoutError(ValueError):
    pass


@dataclass(frozen=True)
class OfflineOracle:
    gold_path: Path
    answer_position: str | None
    criteria: tuple[dict[str, Any], ...]


@dataclass(frozen=True)
class SpreadsheetBenchTask:
    category: str
    source_id: str
    instruction: str
    input_path: Path
    oracle: OfflineOracle

    @property
    def uid(self) -> str:
        return f"{self.category}/{self.source_id}"

    @property
    def opaque_id(self) -> str:
        digest = hashlib.sha256(self.uid.encode("utf-8")).hexdigest()[:24]
        return f"task-{digest}"


@dataclass(frozen=True)
class RuntimeWorkspace:
    root: Path
    input_path: Path
    output_path: Path


def load_spreadsheetbench2(
    dataset_root: str | Path,
    *,
    categories: Iterable[str] = CATEGORIES,
) -> list[SpreadsheetBenchTask]:
    root = Path(dataset_root).expanduser().resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"SpreadsheetBench 2 root not found: {root}")
    tasks: list[SpreadsheetBenchTask] = []
    seen: set[str] = set()
    for category in categories:
        if category not in CATEGORIES:
            raise DatasetLayoutError(f"Unsupported category: {category}")
        category_root = root / category
        manifest_path = category_root / "dataset.json"
        try:
            rows = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise DatasetLayoutError(f"Cannot read {manifest_path}: {exc}") from exc
        if not isinstance(rows, list):
            raise DatasetLayoutError(f"Expected a JSON list in {manifest_path}")
        for index, row in enumerate(rows):
            if not isinstance(row, dict):
                raise DatasetLayoutError(f"Invalid record {index} in {manifest_path}")
            source_id = _required_text(row, "id", manifest_path, index)
            instruction = _required_text(row, "instruction", manifest_path, index)
            task = SpreadsheetBenchTask(
                category=category,
                source_id=source_id,
                instruction=instruction,
                input_path=_workbook_path(
                    category_root,
                    _required_text(row, "spreadsheet_path", manifest_path, index),
                ),
                oracle=OfflineOracle(
                    gold_path=_workbook_path(
                        category_root,
                        _required_text(row, "golden_response_path", manifest_path, index),
                    ),
                    answer_position=_optional_text(row.get("answer_position")),
                    criteria=tuple(dict(item) for item in (row.get("criteria") or []) if isinstance(item, dict)),
                ),
            )
            if task.uid in seen:
                raise DatasetLayoutError(f"Duplicate task: {task.uid}")
            if category == "Visualization" and not task.oracle.criteria:
                raise DatasetLayoutError(f"Visualization task has no criteria: {task.uid}")
            if category != "Visualization" and not task.oracle.answer_position:
                raise DatasetLayoutError(f"Task has no answer_position: {task.uid}")
            seen.add(task.uid)
            tasks.append(task)
    return tasks


def stage_public_workspace(task: SpreadsheetBenchTask, root: Path) -> RuntimeWorkspace:
    """Stage only public task material; source ids and oracle fields stay outside."""

    if root.exists():
        raise FileExistsError(f"Workspace already exists: {root}")
    raw_dir = root / "raw"
    output_dir = root / "output"
    raw_dir.mkdir(parents=True)
    output_dir.mkdir()
    input_path = raw_dir / "input.xlsx"
    output_path = output_dir / "output.xlsx"
    shutil.copy2(task.input_path, input_path)
    (raw_dir / "instruction.txt").write_text(task.instruction.rstrip() + "\n", encoding="utf-8")
    manifest = {
        "schema_version": "tableflow.spreadsheetbench2.public-task.v1",
        "instruction": "raw/instruction.txt",
        "input": "raw/input.xlsx",
        "required_output": "output/output.xlsx",
    }
    (root / "task.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    assert_public_workspace(root)
    return RuntimeWorkspace(root=root, input_path=input_path, output_path=output_path)


def assert_public_workspace(root: Path) -> None:
    expected = {"raw/input.xlsx", "raw/instruction.txt", "task.json"}
    actual = {path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file()}
    if actual != expected:
        raise DatasetLayoutError(
            f"Public workspace allowlist mismatch: missing={sorted(expected - actual)}, "
            f"unexpected={sorted(actual - expected)}"
        )
    text = (root / "task.json").read_text(encoding="utf-8").lower()
    forbidden = ("gold", "golden", "answer_position", "criteria", "expected", "source_id")
    if any(term in text for term in forbidden):
        raise DatasetLayoutError("Oracle material leaked into the public manifest")


def manifest_digest(tasks: Iterable[SpreadsheetBenchTask]) -> str:
    payload = [
        {
            "uid": task.uid,
            "instruction_sha256": hashlib.sha256(task.instruction.encode("utf-8")).hexdigest(),
            "input_sha256": _sha256(task.input_path),
        }
        for task in tasks
    ]
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def safe_component(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", value).strip("._")
    return cleaned[:100] or "task"


def _required_text(row: dict[str, Any], key: str, path: Path, index: int) -> str:
    value = row.get(key)
    if not isinstance(value, str) or not value.strip():
        raise DatasetLayoutError(f"Missing {key} in {path} record {index}")
    return value.strip()


def _optional_text(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _workbook_path(root: Path, relative: str) -> Path:
    candidate = Path(relative)
    if candidate.is_absolute():
        raise DatasetLayoutError(f"Absolute dataset path is forbidden: {relative}")
    resolved = (root / candidate).resolve()
    try:
        resolved.relative_to(root.resolve())
    except ValueError as exc:
        raise DatasetLayoutError(f"Dataset path escapes category root: {relative}") from exc
    if resolved.suffix.lower() != ".xlsx" or not resolved.is_file():
        raise DatasetLayoutError(f"Workbook not found: {resolved}")
    return resolved


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()
