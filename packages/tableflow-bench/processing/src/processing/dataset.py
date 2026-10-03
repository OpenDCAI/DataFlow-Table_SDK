from __future__ import annotations

import hashlib
import json
import shutil
from collections import Counter
from pathlib import Path
from typing import Any, Iterable, Sequence

from .contracts import BenchmarkCase, CATEGORIES, OracleSpec, PublicWorkspace


class DatasetError(ValueError):
    pass


def load_cases(
    data_root: str | Path,
    *,
    categories: Iterable[str] = CATEGORIES,
) -> list[BenchmarkCase]:
    root = resolve_data_root(data_root)

    cases: list[BenchmarkCase] = []
    seen: set[str] = set()
    for category in categories:
        if category not in CATEGORIES:
            raise DatasetError(f"Unsupported category: {category}")
        category_root = (root / category).resolve()
        manifest_path = category_root / "dataset.json"
        try:
            rows = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise DatasetError(f"Cannot read {manifest_path}: {exc}") from exc
        if not isinstance(rows, list):
            raise DatasetError(f"Expected a JSON list in {manifest_path}")

        for index, row in enumerate(rows):
            if not isinstance(row, dict):
                raise DatasetError(f"Record {index} in {manifest_path} is not an object")
            source_id = _required_string(row, "id", manifest_path, index)
            instruction = _required_string(row, "instruction", manifest_path, index)
            case = BenchmarkCase(
                category=category,
                source_id=source_id,
                instruction=instruction,
                input_path=_resolve_workbook(
                    category_root,
                    _required_string(row, "spreadsheet_path", manifest_path, index),
                ),
                category_root=category_root,
                oracle=OracleSpec(
                    gold_path=_resolve_workbook(
                        category_root,
                        _required_string(
                            row,
                            "golden_response_path",
                            manifest_path,
                            index,
                        ),
                    ),
                    answer_position=_optional_string(row.get("answer_position")),
                    criteria=tuple(
                        dict(item)
                        for item in (row.get("criteria") or [])
                        if isinstance(item, dict)
                    ),
                ),
            )
            if case.uid in seen:
                raise DatasetError(f"Duplicate task id: {case.uid}")
            if category == "Visualization" and not case.oracle.criteria:
                raise DatasetError(f"Visualization task has no criteria: {case.uid}")
            if category != "Visualization" and not case.oracle.answer_position:
                raise DatasetError(f"Task has no answer_position: {case.uid}")
            seen.add(case.uid)
            cases.append(case)
    return cases


def inspect_dataset(data_root: str | Path) -> dict[str, Any]:
    root = resolve_data_root(data_root)
    cases = load_cases(root)
    counts = Counter(case.category for case in cases)
    return {
        "data_root": str(root),
        "total": len(cases),
        "categories": {category: counts[category] for category in CATEGORIES},
        "public_digest": public_dataset_digest(cases),
    }


def resolve_data_root(data_root: str | Path) -> Path:
    """Accept either the official repository root or its ``data`` directory."""
    root = Path(data_root).expanduser().resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"SpreadsheetBench 2 data root not found: {root}")
    if all((root / category / "dataset.json").is_file() for category in CATEGORIES):
        return root
    nested = root / "data"
    if all((nested / category / "dataset.json").is_file() for category in CATEGORIES):
        return nested.resolve()
    expected = ", ".join(f"{category}/dataset.json" for category in CATEGORIES)
    raise DatasetError(
        f"Cannot locate SpreadsheetBench 2 manifests below {root}; expected {expected}"
    )


def select_cases(
    cases: Sequence[BenchmarkCase],
    *,
    categories: Iterable[str] | None = None,
    task_uids: Iterable[str] | None = None,
    limit: int | None = None,
) -> list[BenchmarkCase]:
    selected = list(cases)
    if categories:
        category_set = set(categories)
        selected = [case for case in selected if case.category in category_set]
    if task_uids:
        resolved: list[BenchmarkCase] = []
        for requested in dict.fromkeys(task_uids):
            exact = [case for case in selected if case.uid == requested]
            matches = exact or [case for case in selected if case.source_id == requested]
            if not matches:
                raise DatasetError(f"Selected task not found: {requested}")
            if len(matches) > 1:
                choices = ", ".join(case.uid for case in matches)
                raise DatasetError(
                    f"Ambiguous task id {requested!r}; use Category/id: {choices}"
                )
            resolved.append(matches[0])
        selected = resolved
    if limit is not None:
        if limit < 1:
            raise DatasetError("limit must be positive")
        selected = selected[:limit]
    if not selected:
        raise DatasetError("Task selection is empty")
    return selected


def stage_public_workspace(case: BenchmarkCase, root: Path) -> PublicWorkspace:
    if root.exists():
        raise FileExistsError(f"Workspace already exists: {root}")
    output_dir = root / "output"
    input_path = root / case.public_spreadsheet_path
    input_path.parent.mkdir(parents=True)
    output_dir.mkdir()
    output_path = root / case.public_output_path
    shutil.copy2(case.input_path, input_path)
    assert_pristine_workspace(root, case.public_spreadsheet_path)
    return PublicWorkspace(root=root, input_path=input_path, output_path=output_path)


def assert_pristine_workspace(root: Path, expected_input_path: Path) -> None:
    files = {
        path.relative_to(root).as_posix()
        for path in root.rglob("*")
        if path.is_file()
    }
    expected_files = {expected_input_path.as_posix()}
    if files != expected_files:
        raise DatasetError(f"Unexpected files in staged public workspace: {sorted(files)}")


def public_dataset_digest(cases: Iterable[BenchmarkCase]) -> str:
    payload = [
        {
            "uid": case.uid,
            "spreadsheet_path": case.public_spreadsheet_path.as_posix(),
            "instruction_sha256": hashlib.sha256(
                case.instruction.encode("utf-8")
            ).hexdigest(),
            "input_sha256": _sha256(case.input_path),
        }
        for case in cases
    ]
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _required_string(
    row: dict[str, Any],
    key: str,
    manifest_path: Path,
    index: int,
) -> str:
    value = row.get(key)
    if not isinstance(value, str) or not value.strip():
        raise DatasetError(f"Missing {key} in {manifest_path}, record {index}")
    return value.strip()


def _optional_string(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _resolve_workbook(category_root: Path, relative_path: str) -> Path:
    relative = Path(relative_path)
    if relative.is_absolute():
        raise DatasetError(f"Absolute dataset path is forbidden: {relative_path}")
    resolved = (category_root / relative).resolve()
    try:
        resolved.relative_to(category_root)
    except ValueError as exc:
        raise DatasetError(f"Dataset path escapes category root: {relative_path}") from exc
    if resolved.suffix.lower() != ".xlsx" or not resolved.is_file():
        raise DatasetError(f"Workbook not found: {resolved}")
    return resolved


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()
