from __future__ import annotations

import hashlib
import json
import shutil
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Sequence

from openpyxl import load_workbook

from .contracts import PublicWorkspace


SHEETCOPILOT_PROMPT_CONTRACT = "sheetcopilot.public-context-task.v1"
SHEETCOPILOT_SCOPES = ("processing", "core", "pivot", "all")
SHEETCOPILOT_MODELS = (
    "claude-sonnet-5",
    "gpt-5.6-terra",
    "deepseek-v4-flash",
)


class SheetCopilotDatasetError(ValueError):
    pass


@dataclass(frozen=True)
class SheetCopilotCase:
    order: int
    sheet_name: str
    number: int
    context: str
    instruction: str
    categories: tuple[str, ...]
    input_path: Path

    @property
    def uid(self) -> str:
        return f"{self.order}_{self.sheet_name}"

    @property
    def opaque_id(self) -> str:
        digest = hashlib.sha256(self.uid.encode("utf-8")).hexdigest()[:24]
        return f"task-{digest}"

    @property
    def gt_task_name(self) -> str:
        return f"{self.number}_{self.sheet_name}"

    def output_name(self, repeat: int) -> str:
        return f"{self.uid}_{repeat}.xlsx"


@dataclass(frozen=True)
class AdapterTaskCase:
    """Narrow generation-time view: no category, GT, or check-board metadata."""

    instruction: str
    opaque_id: str


def resolve_sheetcopilot_dataset_root(value: str | Path) -> Path:
    root = Path(value).expanduser().resolve()
    candidates = (root, root / "dataset")
    for candidate in candidates:
        if (
            (candidate / "dataset.xlsx").is_file()
            and (candidate / "task_sheets").is_dir()
        ):
            return candidate.resolve()
    raise SheetCopilotDatasetError(
        f"Cannot locate dataset.xlsx and task_sheets below {root}"
    )


def load_sheetcopilot_cases(data_root: str | Path) -> list[SheetCopilotCase]:
    root = resolve_sheetcopilot_dataset_root(data_root)
    workbook = load_workbook(
        root / "dataset.xlsx",
        read_only=True,
        data_only=True,
    )
    try:
        sheet = workbook.active
        rows = sheet.iter_rows(values_only=True)
        try:
            header_values = next(rows)
        except StopIteration as exc:
            raise SheetCopilotDatasetError("dataset.xlsx is empty") from exc
        headers = [str(value or "").strip() for value in header_values]
        required = {"Sheet Name", "No.", "Context", "Instructions", "Categories"}
        missing = sorted(required - set(headers))
        if missing:
            raise SheetCopilotDatasetError(
                "dataset.xlsx is missing columns: " + ", ".join(missing)
            )
        positions = {name: headers.index(name) for name in required}
        order_position = headers.index("Order") if "Order" in headers else None

        cases: list[SheetCopilotCase] = []
        seen: set[str] = set()
        for index, values in enumerate(rows, start=1):
            if not any(value is not None and str(value).strip() for value in values):
                continue
            order = index
            if order_position is not None and order_position < len(values):
                declared_order = _positive_int(values[order_position], "Order", index)
                if declared_order != order:
                    raise SheetCopilotDatasetError(
                        f"Row {index + 1} declares Order={declared_order}, expected {order}"
                    )
            sheet_name = _required_text(
                values[positions["Sheet Name"]], "Sheet Name", index
            )
            number = _positive_int(values[positions["No."]], "No.", index)
            context = _optional_text(values[positions["Context"]])
            instruction = _required_text(
                values[positions["Instructions"]], "Instructions", index
            )
            categories = tuple(
                item.strip()
                for item in _required_text(
                    values[positions["Categories"]], "Categories", index
                ).split(",")
                if item.strip()
            )
            input_path = _source_workbook(root, sheet_name)
            case = SheetCopilotCase(
                order=order,
                sheet_name=sheet_name,
                number=number,
                context=context,
                instruction=instruction,
                categories=categories,
                input_path=input_path,
            )
            if case.uid in seen:
                raise SheetCopilotDatasetError(f"Duplicate task id: {case.uid}")
            seen.add(case.uid)
            cases.append(case)
    finally:
        workbook.close()
    if not cases:
        raise SheetCopilotDatasetError("dataset.xlsx contains no tasks")
    return cases


def select_sheetcopilot_cases(
    cases: Sequence[SheetCopilotCase],
    *,
    scope: str = "processing",
    task_uids: Iterable[str] | None = None,
    limit: int | None = None,
) -> list[SheetCopilotCase]:
    if scope not in SHEETCOPILOT_SCOPES:
        raise SheetCopilotDatasetError(f"Unsupported scope: {scope}")
    selected = [case for case in cases if _in_scope(case, scope)]
    if task_uids:
        resolved: list[SheetCopilotCase] = []
        for requested in dict.fromkeys(str(value) for value in task_uids):
            matches = [
                case
                for case in selected
                if requested in {case.uid, case.opaque_id, case.gt_task_name}
            ]
            if not matches:
                raise SheetCopilotDatasetError(
                    f"Selected task is absent from scope {scope}: {requested}"
                )
            if len(matches) > 1:
                choices = ", ".join(case.uid for case in matches)
                raise SheetCopilotDatasetError(
                    f"Ambiguous task {requested!r}; use one of: {choices}"
                )
            resolved.append(matches[0])
        selected = resolved
    if limit is not None:
        if limit < 1:
            raise SheetCopilotDatasetError("limit must be positive")
        selected = selected[:limit]
    if not selected:
        raise SheetCopilotDatasetError("Task selection is empty")
    return selected


def inspect_sheetcopilot_dataset(data_root: str | Path) -> dict[str, Any]:
    root = resolve_sheetcopilot_dataset_root(data_root)
    cases = load_sheetcopilot_cases(root)
    categories = Counter(category for case in cases for category in case.categories)
    return {
        "dataset_root": str(root),
        "total": len(cases),
        "scopes": {
            scope: len(select_sheetcopilot_cases(cases, scope=scope))
            for scope in SHEETCOPILOT_SCOPES
        },
        "categories": dict(sorted(categories.items())),
        "source_workbooks": len({case.input_path for case in cases}),
        "public_digest": sheetcopilot_public_digest(cases),
    }


def render_sheetcopilot_objective(case: SheetCopilotCase) -> str:
    context = case.context or "No additional context was provided."
    return (
        f"Context:\n{context}\n\n"
        f"Task:\n{case.instruction}\n\n"
        "Workbook conventions:\n"
        "- If the task creates a sheet, insert it to the left of the first existing sheet.\n"
        "- Keep each sheet's table starting at A1 and contiguous."
    )


def render_sheetcopilot_cli_prompt(case: SheetCopilotCase) -> str:
    return (
        "Complete one isolated spreadsheet-processing task.\n\n"
        f"{render_sheetcopilot_objective(case)}\n\n"
        "Workspace contract:\n"
        "- Read the original workbook from input/input.xlsx.\n"
        "- Save the finished workbook exactly to output/output.xlsx.\n"
        "- Do not modify input/input.xlsx.\n"
        "- Do not read or use any file outside this workspace.\n"
        "- Preserve existing data, formulas, formatting, and sheets unless the task "
        "asks to change them.\n"
        "- Work autonomously and finish only after output/output.xlsx is a readable .xlsx file."
    )


def adapter_task_case(case: SheetCopilotCase) -> AdapterTaskCase:
    return AdapterTaskCase(
        instruction=case.instruction,
        opaque_id=case.opaque_id,
    )


def stage_sheetcopilot_workspace(
    case: SheetCopilotCase,
    root: Path,
) -> PublicWorkspace:
    if root.exists():
        raise FileExistsError(f"Workspace already exists: {root}")
    input_dir = root / "input"
    output_dir = root / "output"
    input_dir.mkdir(parents=True)
    output_dir.mkdir()
    input_path = input_dir / "input.xlsx"
    output_path = output_dir / "output.xlsx"
    shutil.copy2(case.input_path, input_path)
    files = {
        path.relative_to(root).as_posix()
        for path in root.rglob("*")
        if path.is_file()
    }
    if files != {"input/input.xlsx"}:
        raise SheetCopilotDatasetError(
            f"Unexpected files in staged workspace: {sorted(files)}"
        )
    return PublicWorkspace(root=root, input_path=input_path, output_path=output_path)


def sheetcopilot_public_digest(cases: Iterable[SheetCopilotCase]) -> str:
    payload = [
        {
            "uid": case.uid,
            "sheet_name": case.sheet_name,
            "number": case.number,
            "context": case.context,
            "instruction": case.instruction,
            "categories": list(case.categories),
            "input_sha256": sha256_file(case.input_path),
        }
        for case in cases
    ]
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def provider_extra_body_for_model(model: str) -> dict[str, Any]:
    if "deepseek-v4" not in model.casefold():
        return {}
    return {
        "chat_template_kwargs": {
            "thinking": True,
            "reasoning_effort": True,
        }
    }


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _in_scope(case: SheetCopilotCase, scope: str) -> bool:
    normalized = {item.casefold() for item in case.categories}
    has_chart = "charts" in normalized
    has_pivot = "pivot table" in normalized
    if scope == "all":
        return True
    if scope == "processing":
        return not has_chart
    if scope == "core":
        return not has_chart and not has_pivot
    return has_pivot and not has_chart


def _source_workbook(root: Path, sheet_name: str) -> Path:
    if Path(sheet_name).name != sheet_name:
        raise SheetCopilotDatasetError(f"Unsafe Sheet Name: {sheet_name!r}")
    source_root = (root / "task_sheets").resolve()
    path = (source_root / f"{sheet_name}.xlsx").resolve()
    try:
        path.relative_to(source_root)
    except ValueError as exc:
        raise SheetCopilotDatasetError(
            f"Source workbook escapes task_sheets: {sheet_name}"
        ) from exc
    if not path.is_file():
        raise SheetCopilotDatasetError(f"Source workbook not found: {path}")
    return path


def _required_text(value: Any, field: str, row_index: int) -> str:
    text = _optional_text(value)
    if not text:
        raise SheetCopilotDatasetError(
            f"Missing {field} in dataset.xlsx row {row_index + 1}"
        )
    return text


def _optional_text(value: Any) -> str:
    return str(value).strip() if value is not None else ""


def _positive_int(value: Any, field: str, row_index: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise SheetCopilotDatasetError(
            f"Invalid {field} in dataset.xlsx row {row_index + 1}: {value!r}"
        ) from exc
    if number < 1 or (isinstance(value, float) and not value.is_integer()):
        raise SheetCopilotDatasetError(
            f"Invalid {field} in dataset.xlsx row {row_index + 1}: {value!r}"
        )
    return number
