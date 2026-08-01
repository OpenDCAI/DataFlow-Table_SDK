from __future__ import annotations

import hashlib
import json
import re
import shutil
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping


SPREADSHEETBENCH_V2_SUITES = (
    "Debugging",
    "Financial_Model",
    "Template",
    "Visualization",
)
RUNTIME_MANIFEST_SCHEMA = "spreadsheetbench_v2.task.v1"


class SpreadsheetBenchV2LayoutError(ValueError):
    """Raised when the source dataset does not satisfy the public/oracle contract."""


@dataclass(frozen=True)
class OfflineEvaluationSpec:
    """Oracle material for post-run scoring; never serialize this into a runtime workspace."""

    task_key: str
    gold_workbook_path: Path
    answer_locator: str | None
    evaluator_task_id: str | None
    evaluator_category: str | None
    evaluator_criteria: tuple[Mapping[str, Any], ...]


@dataclass(frozen=True)
class SpreadsheetBenchV2Task:
    suite: str
    source_id: str
    task_key: str
    instruction: str
    public_input_path: Path
    offline_evaluation: OfflineEvaluationSpec


@dataclass(frozen=True)
class SpreadsheetBenchV2Manifest:
    source_root: Path
    tasks: tuple[SpreadsheetBenchV2Task, ...]

    def task(self, task_key: str) -> SpreadsheetBenchV2Task:
        for item in self.tasks:
            if item.task_key == task_key:
                return item
        raise KeyError(task_key)

    def counts_by_suite(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for item in self.tasks:
            counts[item.suite] = counts.get(item.suite, 0) + 1
        return counts

    def layout_statistics(self) -> dict[str, dict[str, int]]:
        """Summarize the public-input and offline-evaluation layouts by suite."""

        statistics: dict[str, dict[str, int]] = {}
        for task in self.tasks:
            summary = statistics.setdefault(
                task.suite,
                {
                    "task_count": 0,
                    "public_input_count": 0,
                    "gold_reference_count": 0,
                    "answer_locator_count": 0,
                    "evaluator_criteria_count": 0,
                },
            )
            summary["task_count"] += 1
            summary["public_input_count"] += 1
            summary["gold_reference_count"] += 1
            summary["answer_locator_count"] += int(task.offline_evaluation.answer_locator is not None)
            summary["evaluator_criteria_count"] += int(bool(task.offline_evaluation.evaluator_criteria))
        return statistics


@dataclass(frozen=True)
class RuntimeTaskWorkspace:
    """Public-only paths that may be passed to an agent runtime."""

    task_key: str
    root: Path
    raw_dir: Path
    input_workbook: Path
    instruction_file: Path
    public_manifest_file: Path
    output_dir: Path


def build_spreadsheetbench_v2_manifest(
    dataset_root: str | Path,
    *,
    suites: Iterable[str] = SPREADSHEETBENCH_V2_SUITES,
) -> SpreadsheetBenchV2Manifest:
    """Load official v2 metadata while keeping public inputs and oracle data separate."""

    root = Path(dataset_root).expanduser().resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"SpreadsheetBench v2 root not found: {root}")

    tasks: list[SpreadsheetBenchV2Task] = []
    seen_keys: set[str] = set()
    for suite in suites:
        suite_name = str(suite).strip()
        if not suite_name or Path(suite_name).name != suite_name:
            raise SpreadsheetBenchV2LayoutError(f"Invalid suite name: {suite!r}")
        suite_root = root / suite_name
        dataset_path = suite_root / "dataset.json"
        if not dataset_path.is_file():
            raise FileNotFoundError(f"Missing dataset.json for {suite_name}: {dataset_path}")
        records = _read_dataset_json(dataset_path)
        for index, record in enumerate(records):
            task = _parse_task_record(suite_name, suite_root, record, index=index)
            if task.task_key in seen_keys:
                raise SpreadsheetBenchV2LayoutError(f"Duplicate task key: {task.task_key}")
            seen_keys.add(task.task_key)
            tasks.append(task)

    return SpreadsheetBenchV2Manifest(source_root=root, tasks=tuple(tasks))


def build_public_runtime_manifest(task: SpreadsheetBenchV2Task) -> dict[str, Any]:
    """Return the complete metadata allowed inside a runtime task directory."""

    return {
        "schema_version": RUNTIME_MANIFEST_SCHEMA,
        "task": {
            "instruction": "raw/instruction.txt",
            "inputs": [
                {
                    "path": "raw/input.xlsx",
                    "media_type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                }
            ],
        },
        "runtime": {
            "output_directory": "output",
            "suggested_output": "output/result.xlsx",
        },
    }


def runtime_workspace_name(task: SpreadsheetBenchV2Task) -> str:
    fingerprint = hashlib.sha256()
    fingerprint.update(task.instruction.encode("utf-8"))
    with task.public_input_path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            fingerprint.update(block)
    return f"task-{fingerprint.hexdigest()[:16]}"


def stage_runtime_task(
    task: SpreadsheetBenchV2Task,
    runtime_root: str | Path,
) -> RuntimeTaskWorkspace:
    """Create a fresh public-only workspace by copying exactly one input workbook.

    The source filename and source directory are intentionally discarded. The returned
    object contains no Gold path, answer range, rubric, or evaluator reference.
    """

    root = Path(runtime_root).expanduser()
    if root.exists() and root.is_symlink():
        raise SpreadsheetBenchV2LayoutError(f"Runtime root may not be a symlink: {root}")
    root.mkdir(parents=True, exist_ok=True)
    root = root.resolve()

    workspace_name = runtime_workspace_name(task)
    final_dir = root / workspace_name
    if final_dir.exists():
        raise FileExistsError(f"Runtime workspace already exists: {final_dir}")

    staging_dir = root / f".{workspace_name}.staging-{uuid.uuid4().hex}"
    try:
        raw_dir = staging_dir / "raw"
        output_dir = staging_dir / "output"
        raw_dir.mkdir(parents=True)
        output_dir.mkdir()
        shutil.copy2(task.public_input_path, raw_dir / "input.xlsx")
        (raw_dir / "instruction.txt").write_text(task.instruction.rstrip() + "\n", encoding="utf-8")
        (staging_dir / "task_manifest.json").write_text(
            json.dumps(build_public_runtime_manifest(task), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        assert_runtime_workspace_isolated(staging_dir)
        staging_dir.rename(final_dir)
    except Exception:
        shutil.rmtree(staging_dir, ignore_errors=True)
        raise

    return RuntimeTaskWorkspace(
        task_key=task.task_key,
        root=final_dir,
        raw_dir=final_dir / "raw",
        input_workbook=final_dir / "raw" / "input.xlsx",
        instruction_file=final_dir / "raw" / "instruction.txt",
        public_manifest_file=final_dir / "task_manifest.json",
        output_dir=final_dir / "output",
    )


def assert_runtime_workspace_isolated(workspace_root: str | Path) -> None:
    """Validate the initial runtime layout using an explicit public-file allowlist."""

    root = Path(workspace_root)
    if not root.is_dir() or root.is_symlink():
        raise SpreadsheetBenchV2LayoutError(f"Invalid runtime workspace: {root}")

    expected_files = {
        "raw/input.xlsx",
        "raw/instruction.txt",
        "task_manifest.json",
    }
    actual_files: set[str] = set()
    for path in root.rglob("*"):
        if path.is_symlink():
            raise SpreadsheetBenchV2LayoutError(f"Runtime workspace contains a symlink: {path}")
        if path.is_file():
            actual_files.add(path.relative_to(root).as_posix())
    if actual_files != expected_files:
        unexpected = sorted(actual_files - expected_files)
        missing = sorted(expected_files - actual_files)
        raise SpreadsheetBenchV2LayoutError(
            f"Runtime workspace violates public allowlist; unexpected={unexpected}, missing={missing}"
        )
    if not (root / "output").is_dir():
        raise SpreadsheetBenchV2LayoutError("Runtime workspace is missing output directory")

    try:
        public_manifest = json.loads((root / "task_manifest.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SpreadsheetBenchV2LayoutError(f"Invalid public runtime manifest: {exc}") from exc
    if public_manifest.get("schema_version") != RUNTIME_MANIFEST_SCHEMA:
        raise SpreadsheetBenchV2LayoutError("Unexpected runtime manifest schema")
    _reject_oracle_keys(public_manifest)


def _read_dataset_json(path: Path) -> list[Mapping[str, Any]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise SpreadsheetBenchV2LayoutError(f"Cannot parse {path}: {exc}") from exc
    if not isinstance(data, list):
        raise SpreadsheetBenchV2LayoutError(f"dataset.json must contain a list: {path}")
    for index, record in enumerate(data):
        if not isinstance(record, Mapping):
            raise SpreadsheetBenchV2LayoutError(f"Record {index} in {path} is not an object")
    return data


def _parse_task_record(
    suite: str,
    suite_root: Path,
    record: Mapping[str, Any],
    *,
    index: int,
) -> SpreadsheetBenchV2Task:
    context = f"{suite}/dataset.json record {index}"
    source_id = _required_text(record, "id", context)
    instruction = _required_text(record, "instruction", context)
    public_input = _resolve_workbook_path(
        suite_root,
        _required_text(record, "spreadsheet_path", context),
        field="spreadsheet_path",
        context=context,
    )
    gold_workbook = _resolve_workbook_path(
        suite_root,
        _required_text(record, "golden_response_path", context),
        field="golden_response_path",
        context=context,
    )
    if public_input == gold_workbook:
        raise SpreadsheetBenchV2LayoutError(f"Public input and Gold workbook are identical in {context}")

    answer_position_raw = record.get("answer_position")
    answer_locator = str(answer_position_raw).strip() if answer_position_raw is not None else None
    criteria_raw = record.get("criteria", ())
    if criteria_raw is None:
        criteria_raw = ()
    if not isinstance(criteria_raw, (list, tuple)) or any(not isinstance(item, Mapping) for item in criteria_raw):
        raise SpreadsheetBenchV2LayoutError(f"criteria must be a list of objects in {context}")
    evaluator_criteria = tuple(dict(item) for item in criteria_raw)

    if suite == "Visualization":
        if not evaluator_criteria:
            raise SpreadsheetBenchV2LayoutError(f"Visualization task lacks offline criteria in {context}")
    elif not answer_locator:
        raise SpreadsheetBenchV2LayoutError(f"Task lacks offline answer_position in {context}")

    task_key = f"{suite}/{source_id}"
    offline = OfflineEvaluationSpec(
        task_key=task_key,
        gold_workbook_path=gold_workbook,
        answer_locator=answer_locator or None,
        evaluator_task_id=_optional_text(record, "task_id"),
        evaluator_category=_optional_text(record, "category"),
        evaluator_criteria=evaluator_criteria,
    )
    return SpreadsheetBenchV2Task(
        suite=suite,
        source_id=source_id,
        task_key=task_key,
        instruction=instruction,
        public_input_path=public_input,
        offline_evaluation=offline,
    )


def _required_text(record: Mapping[str, Any], field: str, context: str) -> str:
    value = record.get(field)
    if not isinstance(value, str) or not value.strip():
        raise SpreadsheetBenchV2LayoutError(f"Missing non-empty {field} in {context}")
    return value.strip()


def _optional_text(record: Mapping[str, Any], field: str) -> str | None:
    value = record.get(field)
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise SpreadsheetBenchV2LayoutError(f"Invalid optional {field}")
    return value.strip()


def _resolve_workbook_path(
    suite_root: Path,
    relative_path: str,
    *,
    field: str,
    context: str,
) -> Path:
    candidate = Path(relative_path)
    if candidate.is_absolute():
        raise SpreadsheetBenchV2LayoutError(f"Absolute {field} is forbidden in {context}: {relative_path}")
    resolved_root = suite_root.resolve()
    resolved = (resolved_root / candidate).resolve()
    try:
        resolved.relative_to(resolved_root)
    except ValueError as exc:
        raise SpreadsheetBenchV2LayoutError(f"{field} escapes suite root in {context}: {relative_path}") from exc
    if resolved.suffix.lower() != ".xlsx" or not resolved.is_file():
        raise SpreadsheetBenchV2LayoutError(f"Missing .xlsx {field} in {context}: {resolved}")
    return resolved


def _reject_oracle_keys(value: Any) -> None:
    forbidden = {"gold", "golden", "answer", "answer_position", "criteria", "evaluator", "expected"}
    if isinstance(value, Mapping):
        for key, child in value.items():
            normalized = re.sub(r"[^a-z0-9]+", "_", str(key).lower()).strip("_")
            if normalized in forbidden or any(part in forbidden for part in normalized.split("_")):
                raise SpreadsheetBenchV2LayoutError(f"Oracle key leaked into runtime manifest: {key}")
            _reject_oracle_keys(child)
    elif isinstance(value, (list, tuple)):
        for child in value:
            _reject_oracle_keys(child)
