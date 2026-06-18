from __future__ import annotations

import json
import math
import re
from copy import copy, deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from openpyxl import load_workbook
from openpyxl.styles import Alignment, Font, PatternFill


PLAN_VERSION = "table_operator_plan.v1"

FORBIDDEN_PATH_TOKENS = {
    "answer",
    "answers",
    "eval.py",
    "gold",
    "golden",
    "ground_truth",
    "hidden",
    "solution",
    "solutions",
}

WORKBOOK_OPERATORS = {
    "load_workbook",
    "write_workbook",
    "create_sheet",
    "rename_sheet",
    "delete_sheet",
    "set_cell",
    "copy_cell",
    "set_range_values",
    "insert_rows",
    "delete_rows",
    "insert_columns",
    "delete_columns",
    "set_cell_format",
    "freeze_panes",
    "auto_filter",
    "validate_workbook",
}

SUPPORTED_READ_SUFFIXES = {".csv", ".tsv", ".xlsx", ".xls", ".json", ".jsonl"}
SUPPORTED_WRITE_SUFFIXES = {".csv", ".tsv", ".xlsx", ".xls", ".json", ".jsonl"}

AGGREGATIONS = {
    "sum",
    "mean",
    "avg",
    "count",
    "size",
    "min",
    "max",
    "first",
    "last",
    "nunique",
    "median",
}


class OperatorPlanError(ValueError):
    """Raised when a structured table operator plan is invalid or unsafe."""


@dataclass
class OperatorExecution:
    status: str
    output_files: list[str] = field(default_factory=list)
    trace: list[dict[str, Any]] = field(default_factory=list)
    errors: list[dict[str, Any]] = field(default_factory=list)
    frame_summaries: dict[str, dict[str, Any]] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "output_files": self.output_files,
            "trace": self.trace,
            "errors": self.errors,
            "frame_summaries": self.frame_summaries,
        }


def execute_operator_plan(
    plan: str | dict[str, Any],
    *,
    input_dir: str | Path,
    output_dir: str | Path,
    max_rows: int = 1_000_000,
) -> dict[str, Any]:
    """Execute a fixed table-operator JSON plan without running model code.

    The model is allowed to choose operator names and parameters only. All
    operations are executed by this audited runtime using pandas primitives.
    """

    parsed = normalize_operator_plan(_parse_plan(plan))
    if _is_workbook_plan(parsed):
        return _execute_workbook_plan(parsed, input_dir=input_dir, output_dir=output_dir)

    input_root = Path(input_dir).resolve()
    output_root = Path(output_dir).resolve()
    output_root.mkdir(parents=True, exist_ok=True)
    frames: dict[str, pd.DataFrame] = {}
    trace: list[dict[str, Any]] = []
    outputs: list[str] = []

    steps = parsed.get("steps")
    if not isinstance(steps, list) or not steps:
        raise OperatorPlanError("Plan must contain a non-empty steps list")

    for index, step in enumerate(steps):
        if not isinstance(step, dict):
            raise OperatorPlanError(f"Step {index} must be an object")
        op = str(step.get("op") or "").strip()
        if not op:
            raise OperatorPlanError(f"Step {index} missing op")

        before = dict(frames)
        result = _execute_step(
            op=op,
            step=step,
            frames=frames,
            input_root=input_root,
            output_root=output_root,
        )
        if result:
            outputs.extend(result)
        _enforce_frame_limits(frames, max_rows=max_rows)
        trace.append(
            {
                "step_index": index,
                "op": op,
                "as": step.get("as"),
                "frame_count_before": len(before),
                "frame_count_after": len(frames),
                "frames": {name: _summarize_frame(df) for name, df in frames.items()},
            }
        )

    output_spec = parsed.get("output")
    if isinstance(output_spec, dict):
        frame_name = output_spec.get("frame")
        file_name = output_spec.get("file")
        if frame_name and file_name:
            outputs.append(
                str(
                    _write_table(
                        _get_frame(frames, str(frame_name)),
                        output_root,
                        str(file_name),
                        output_spec,
                    )
                )
            )

    return OperatorExecution(
        status="ok",
        output_files=_dedupe_preserve(outputs),
        trace=trace,
        frame_summaries={name: _summarize_frame(df) for name, df in frames.items()},
    ).to_dict()


def operator_catalog() -> dict[str, Any]:
    """Return the public operator schema summary used in prompts/tool specs."""

    return {
        "version": PLAN_VERSION,
        "routing": {
            "dataframe_kind": "Use for CSV/TSV/JSON or xlsx-as-table ETL: rows, columns, joins, filters, aggregates.",
            "workbook_kind": "Use for spreadsheet files when sheet/cell/range/formula/style structure must be preserved.",
            "selection_rule": "Set kind='workbook' or use workbook operators for SpreadsheetBench-style tasks.",
        },
        "plan_shape": {
            "version": PLAN_VERSION,
            "kind": "dataframe",
            "steps": [{"op": "load_table", "file": "input.csv", "as": "input"}],
            "output": {"frame": "final", "file": "gt.csv"},
        },
        "dataframe_operators": [
            "load_table",
            "write_table",
            "select_columns",
            "drop_columns",
            "rename_columns",
            "filter_rows",
            "sort_rows",
            "top_k",
            "deduplicate_rows",
            "join_tables",
            "groupby_aggregate",
            "fill_missing",
            "replace_values",
            "map_values",
            "derive_column",
            "concat_tables",
            "pivot_table",
            "melt_table",
            "transpose_table",
            "sort_columns",
            "validate_frame",
        ],
        "workbook_plan_shape": {
            "version": PLAN_VERSION,
            "kind": "workbook",
            "steps": [
                {"op": "load_workbook", "file": "input.xlsx", "as": "wb"},
                {"op": "set_cell", "workbook": "wb", "sheet": "Sheet1", "cell": "A1", "value": "done"},
                {"op": "write_workbook", "workbook": "wb", "file": "output.xlsx"},
            ],
        },
        "workbook_operators": sorted(WORKBOOK_OPERATORS),
        "operators": [
            "load_table",
            "write_table",
            "select_columns",
            "drop_columns",
            "rename_columns",
            "filter_rows",
            "sort_rows",
            "top_k",
            "deduplicate_rows",
            "join_tables",
            "groupby_aggregate",
            "fill_missing",
            "replace_values",
            "map_values",
            "derive_column",
            "concat_tables",
            "pivot_table",
            "melt_table",
            "transpose_table",
            "sort_columns",
            "validate_frame",
            *sorted(WORKBOOK_OPERATORS),
        ],
        "predicate_ops": [
            "eq",
            "ne",
            "gt",
            "ge",
            "lt",
            "le",
            "isin",
            "notin",
            "contains",
            "startswith",
            "endswith",
            "matches_regex",
            "isna",
            "notna",
            "between",
        ],
        "derive_ops": [
            "copy",
            "constant",
            "coalesce",
            "concat",
            "template",
            "conditional_template",
            "split_part",
            "regex_extract",
            "datetime_component",
            "lower",
            "upper",
            "title",
            "strip",
            "astype",
            "round",
            "arithmetic",
            "minmax_normalize",
            "zscore",
            "case_when",
            "row_sum",
            "row_mean",
        ],
    }


def normalize_operator_plan(plan: dict[str, Any]) -> dict[str, Any]:
    """Normalize common model-emitted aliases into the canonical plan shape.

    This does not infer task semantics. It only rewrites API-equivalent spellings
    such as delimiter->separator or left_operand->{'column': ...}.
    """

    normalized = deepcopy(plan)
    normalized.setdefault("version", PLAN_VERSION)
    steps = normalized.get("steps")
    if not isinstance(steps, list):
        return normalized
    for step in steps:
        if not isinstance(step, dict):
            continue
        _normalize_top_level_operator_alias(step)
        op = str(step.get("op") or "")
        if op == "join_tables":
            _normalize_join_step(step)
        elif op == "derive_column":
            _normalize_derive_step(step)
        elif op == "sort_rows":
            _normalize_sort_step(step)
        elif op in {"replace_values", "map_values"}:
            _normalize_mapping_step(step)
        elif op == "filter_rows":
            _normalize_filter_step(step)
    return normalized


def _normalize_top_level_operator_alias(step: dict[str, Any]) -> None:
    op = str(step.get("op") or "")
    if op == "sort_columns_alphabetically":
        step["op"] = "sort_columns"
        step.setdefault("mode", "alphabetical")
        return
    if op == "round":
        column = step.get("column", step.get("source_column"))
        step["op"] = "derive_column"
        step["operation"] = "round"
        if column is not None:
            step.setdefault("source_column", column)
            step.setdefault("target_column", column)
        return
    arithmetic_map = {
        "add": "+",
        "subtract": "-",
        "multiply": "*",
        "divide": "/",
    }
    if op in arithmetic_map:
        step["op"] = "derive_column"
        step["operation"] = "arithmetic"
        step.setdefault("operator", arithmetic_map[op])
        if "target_column" not in step:
            step["target_column"] = str(step.get("as") or "derived")


def _normalize_join_step(step: dict[str, Any]) -> None:
    on = step.get("on")
    if isinstance(on, list) and on and all(isinstance(item, dict) for item in on):
        left_on: list[str] = []
        right_on: list[str] = []
        for item in on:
            left_on.append(str(item.get("left") or item.get("left_on") or item.get("source")))
            right_on.append(str(item.get("right") or item.get("right_on") or item.get("target")))
        step.pop("on", None)
        step.setdefault("left_on", left_on)
        step.setdefault("right_on", right_on)


def _normalize_derive_step(step: dict[str, Any]) -> None:
    operation = str(step.get("operation") or "").strip().lower()
    operation_aliases = {
        "zscore_normalize": "zscore",
        "z_score": "zscore",
        "standardize": "zscore",
        "standard_score": "zscore",
        "min_max": "minmax_normalize",
        "minmax": "minmax_normalize",
        "normalize_minmax": "minmax_normalize",
    }
    operation = operation_aliases.get(operation, operation)
    if operation:
        step["operation"] = operation
    if "source_columns" in step and "columns" not in step:
        step["columns"] = step["source_columns"]
    if operation == "arithmetic":
        expression = str(step.get("expression") or "")
        zscore_match = re.fullmatch(
            r"\(?\s*([A-Za-z_][A-Za-z0-9_. ]*)\s*-\s*mean\(\s*\1\s*\)\s*\)?\s*/\s*std\(\s*\1\s*\)",
            expression,
            flags=re.IGNORECASE,
        )
        if zscore_match:
            step["operation"] = "zscore"
            step.setdefault("source_column", zscore_match.group(1).strip())
            return
        if "left_operand" in step and "left" not in step:
            step["left"] = _operand_to_term(step["left_operand"])
        if "right_operand" in step and "right" not in step:
            step["right"] = _operand_to_term(step["right_operand"])
        if "left_column" in step and "left" not in step:
            step["left"] = {"column": step["left_column"]}
        if "right_column" in step and "right" not in step:
            step["right"] = {"column": step["right_column"]}
    if operation == "split_part":
        if "delimiter" in step and "separator" not in step:
            step["separator"] = step["delimiter"]
        if "part_index" in step and "index" not in step:
            step["index"] = step["part_index"]
        if "index" in step:
            step["index"] = _part_index(step["index"])


def _operand_to_term(value: Any) -> Any:
    if isinstance(value, str):
        return {"column": value}
    return value


def _normalize_sort_step(step: dict[str, Any]) -> None:
    raw = step.get("by", step.get("columns"))
    if isinstance(raw, list) and raw and all(isinstance(item, dict) for item in raw):
        for item in raw:
            if "ascending" in item and "order" not in item:
                item["order"] = "asc" if bool(item["ascending"]) else "desc"


def _normalize_mapping_step(step: dict[str, Any]) -> None:
    if "column" in step and "columns" not in step and "source_column" not in step:
        step["source_column"] = step["column"]
    if "replacements" in step and "mapping" not in step:
        replacements = step["replacements"]
        if isinstance(replacements, list):
            step["mapping"] = {
                item.get("from"): item.get("to")
                for item in replacements
                if isinstance(item, dict) and "from" in item
            }
        elif isinstance(replacements, dict):
            step["mapping"] = replacements


def _normalize_filter_step(step: dict[str, Any]) -> None:
    conditions = step.get("conditions")
    if not isinstance(conditions, list):
        return
    for condition in conditions:
        _normalize_condition(condition)


def _normalize_condition(condition: Any) -> None:
    if isinstance(condition, list):
        for item in condition:
            _normalize_condition(item)
        return
    if not isinstance(condition, dict):
        return
    if "when" in condition:
        _normalize_condition(condition["when"])
    for key in ("all", "any"):
        if key in condition:
            _normalize_condition(condition[key])
    if "not" in condition:
        _normalize_condition(condition["not"])


def _parse_plan(plan: str | dict[str, Any]) -> dict[str, Any]:
    if isinstance(plan, str):
        try:
            parsed = json.loads(plan)
        except json.JSONDecodeError as exc:
            raise OperatorPlanError(f"Plan is not valid JSON: {exc}") from exc
    elif isinstance(plan, dict):
        parsed = plan
    else:
        raise OperatorPlanError("Plan must be a JSON string or dict")

    version = str(parsed.get("version") or "").strip()
    if version and version != PLAN_VERSION:
        raise OperatorPlanError(f"Unsupported plan version: {version}")
    return parsed


def _is_workbook_plan(plan: dict[str, Any]) -> bool:
    kind = str(plan.get("kind", plan.get("mode", ""))).strip().lower()
    if kind in {"workbook", "spreadsheet", "excel"}:
        return True
    for step in plan.get("steps", []) or []:
        if isinstance(step, dict) and str(step.get("op") or "") in WORKBOOK_OPERATORS:
            return True
    return False


def _execute_workbook_plan(
    plan: dict[str, Any],
    *,
    input_dir: str | Path,
    output_dir: str | Path,
) -> dict[str, Any]:
    input_root = Path(input_dir).resolve()
    output_root = Path(output_dir).resolve()
    output_root.mkdir(parents=True, exist_ok=True)
    workbooks: dict[str, Any] = {}
    trace: list[dict[str, Any]] = []
    outputs: list[str] = []
    steps = plan.get("steps")
    if not isinstance(steps, list) or not steps:
        raise OperatorPlanError("Workbook plan must contain a non-empty steps list")

    for index, step in enumerate(steps):
        if not isinstance(step, dict):
            raise OperatorPlanError(f"Workbook step {index} must be an object")
        op = str(step.get("op") or "").strip()
        if op not in WORKBOOK_OPERATORS:
            raise OperatorPlanError(f"Unsupported workbook operator: {op}")
        new_outputs = _execute_workbook_step(
            op=op,
            step=step,
            workbooks=workbooks,
            input_root=input_root,
            output_root=output_root,
        )
        outputs.extend(new_outputs)
        trace.append(
            {
                "step_index": index,
                "op": op,
                "as": step.get("as"),
                "workbooks": {name: _summarize_workbook(wb) for name, wb in workbooks.items()},
            }
        )

    return OperatorExecution(
        status="ok",
        output_files=_dedupe_preserve(outputs),
        trace=trace,
        frame_summaries={name: _summarize_workbook(wb) for name, wb in workbooks.items()},
    ).to_dict()


def _execute_workbook_step(
    *,
    op: str,
    step: dict[str, Any],
    workbooks: dict[str, Any],
    input_root: Path,
    output_root: Path,
) -> list[str]:
    if op == "load_workbook":
        alias = _require_alias(step.get("as"))
        path = _safe_path(input_root, str(_require(step, "file")), for_output=False)
        if path.suffix.lower() not in {".xlsx", ".xlsm", ".xltx", ".xltm"}:
            raise OperatorPlanError(f"Unsupported workbook suffix: {path.suffix}")
        workbooks[alias] = load_workbook(path, data_only=bool(step.get("data_only", False)))
        return []
    if op == "write_workbook":
        wb = _get_workbook(workbooks, str(_require(step, "workbook")))
        path = _safe_path(output_root, str(_require(step, "file")), for_output=True)
        if path.suffix.lower() not in {".xlsx", ".xlsm"}:
            raise OperatorPlanError(f"Unsupported workbook output suffix: {path.suffix}")
        path.parent.mkdir(parents=True, exist_ok=True)
        wb.save(path)
        return [str(path)]
    if op == "create_sheet":
        wb = _get_workbook(workbooks, str(_require(step, "workbook")))
        title = str(_require(step, "sheet"))
        if title not in wb.sheetnames:
            wb.create_sheet(title=title, index=step.get("index"))
        return []
    if op == "rename_sheet":
        wb = _get_workbook(workbooks, str(_require(step, "workbook")))
        ws = _get_sheet(wb, str(_require(step, "sheet")))
        ws.title = str(_require(step, "new_name"))
        return []
    if op == "delete_sheet":
        wb = _get_workbook(workbooks, str(_require(step, "workbook")))
        ws = _get_sheet(wb, str(_require(step, "sheet")))
        if len(wb.sheetnames) <= 1:
            raise OperatorPlanError("Cannot delete the last worksheet")
        wb.remove(ws)
        return []
    if op == "set_cell":
        wb = _get_workbook(workbooks, str(_require(step, "workbook")))
        ws = _get_sheet(wb, str(_require(step, "sheet")))
        cell = ws[str(_require(step, "cell"))]
        if "formula" in step:
            formula = str(step["formula"])
            cell.value = formula if formula.startswith("=") else "=" + formula
        else:
            cell.value = step.get("value")
        _apply_cell_format(cell, step.get("format", {}))
        return []
    if op == "copy_cell":
        wb = _get_workbook(workbooks, str(_require(step, "workbook")))
        source_ws = _get_sheet(wb, str(_require(step, "source_sheet")))
        target_ws = _get_sheet(wb, str(step.get("target_sheet", step.get("source_sheet"))))
        source = source_ws[str(_require(step, "source_cell"))]
        target = target_ws[str(_require(step, "target_cell"))]
        target.value = source.value
        if bool(step.get("copy_style", True)):
            target.font = copy(source.font)
            target.fill = copy(source.fill)
            target.border = copy(source.border)
            target.alignment = copy(source.alignment)
            target.number_format = source.number_format
        return []
    if op == "set_range_values":
        wb = _get_workbook(workbooks, str(_require(step, "workbook")))
        ws = _get_sheet(wb, str(_require(step, "sheet")))
        start_cell = str(_require(step, "start_cell"))
        values = step.get("values")
        if not isinstance(values, list) or not all(isinstance(row, list) for row in values):
            raise OperatorPlanError("set_range_values values must be a 2D list")
        start = ws[start_cell]
        for row_offset, row in enumerate(values):
            for col_offset, value in enumerate(row):
                ws.cell(row=start.row + row_offset, column=start.column + col_offset, value=value)
        return []
    if op in {"insert_rows", "delete_rows"}:
        wb = _get_workbook(workbooks, str(_require(step, "workbook")))
        ws = _get_sheet(wb, str(_require(step, "sheet")))
        idx = int(_require(step, "idx"))
        amount = int(step.get("amount", 1))
        if op == "insert_rows":
            ws.insert_rows(idx, amount=amount)
        else:
            ws.delete_rows(idx, amount=amount)
        return []
    if op in {"insert_columns", "delete_columns"}:
        wb = _get_workbook(workbooks, str(_require(step, "workbook")))
        ws = _get_sheet(wb, str(_require(step, "sheet")))
        idx = int(_require(step, "idx"))
        amount = int(step.get("amount", 1))
        if op == "insert_columns":
            ws.insert_cols(idx, amount=amount)
        else:
            ws.delete_cols(idx, amount=amount)
        return []
    if op == "set_cell_format":
        wb = _get_workbook(workbooks, str(_require(step, "workbook")))
        ws = _get_sheet(wb, str(_require(step, "sheet")))
        for cell_ref in _string_list(_require(step, "cells"), "cells"):
            _apply_cell_format(ws[cell_ref], step)
        return []
    if op == "freeze_panes":
        wb = _get_workbook(workbooks, str(_require(step, "workbook")))
        ws = _get_sheet(wb, str(_require(step, "sheet")))
        ws.freeze_panes = str(step.get("cell", "A1"))
        return []
    if op == "auto_filter":
        wb = _get_workbook(workbooks, str(_require(step, "workbook")))
        ws = _get_sheet(wb, str(_require(step, "sheet")))
        ws.auto_filter.ref = str(_require(step, "range"))
        return []
    if op == "validate_workbook":
        _validate_workbook(workbooks, step)
        return []
    raise OperatorPlanError(f"Unsupported workbook operator: {op}")


def _get_workbook(workbooks: dict[str, Any], name: str) -> Any:
    if name not in workbooks:
        raise OperatorPlanError(f"Unknown workbook: {name}")
    return workbooks[name]


def _get_sheet(workbook: Any, sheet_name: str) -> Any:
    if sheet_name not in workbook.sheetnames:
        raise OperatorPlanError(f"Workbook missing sheet: {sheet_name}; available={workbook.sheetnames}")
    return workbook[sheet_name]


def _apply_cell_format(cell: Any, spec: Any) -> None:
    if not isinstance(spec, dict):
        return
    if "number_format" in spec:
        cell.number_format = str(spec["number_format"])
    if "bold" in spec:
        cell.font = Font(
            name=cell.font.name,
            size=cell.font.sz,
            bold=bool(spec["bold"]),
            italic=cell.font.italic,
            color=cell.font.color,
        )
    if "fill_color" in spec:
        color = str(spec["fill_color"]).replace("#", "")
        cell.fill = PatternFill(fill_type="solid", fgColor=color)
    if "horizontal" in spec or "vertical" in spec or "wrap_text" in spec:
        cell.alignment = Alignment(
            horizontal=spec.get("horizontal", cell.alignment.horizontal),
            vertical=spec.get("vertical", cell.alignment.vertical),
            wrap_text=bool(spec.get("wrap_text", cell.alignment.wrap_text)),
        )


def _validate_workbook(workbooks: dict[str, Any], step: dict[str, Any]) -> None:
    wb = _get_workbook(workbooks, str(_require(step, "workbook")))
    required_sheets = step.get("required_sheets", [])
    for sheet in _string_list(required_sheets, "required_sheets") if required_sheets else []:
        _get_sheet(wb, sheet)
    required_cells = step.get("required_cells", [])
    if required_cells:
        for item in required_cells:
            if not isinstance(item, dict):
                raise OperatorPlanError("required_cells entries must be objects")
            ws = _get_sheet(wb, str(_require(item, "sheet")))
            _ = ws[str(_require(item, "cell"))]


def _summarize_workbook(workbook: Any) -> dict[str, Any]:
    return {
        "sheets": [
            {
                "name": sheet,
                "max_row": int(workbook[sheet].max_row),
                "max_column": int(workbook[sheet].max_column),
            }
            for sheet in workbook.sheetnames
        ]
    }


def _execute_step(
    *,
    op: str,
    step: dict[str, Any],
    frames: dict[str, pd.DataFrame],
    input_root: Path,
    output_root: Path,
) -> list[str]:
    if op == "load_table":
        alias = _require_alias(step.get("as"))
        path = _safe_path(input_root, str(_require(step, "file")), for_output=False)
        frames[alias] = _read_table(path, step)
        return []
    if op == "write_table":
        df = _get_frame(frames, str(_require(step, "frame")))
        path = _write_table(df, output_root, str(_require(step, "file")), step)
        return [str(path)]
    if op == "select_columns":
        df = _get_frame(frames, str(_require(step, "frame")))
        columns = _string_list(_require(step, "columns"), "columns")
        _require_columns(df, columns, "select_columns")
        frames[_output_alias(step)] = df.loc[:, columns].copy()
        return []
    if op == "drop_columns":
        df = _get_frame(frames, str(_require(step, "frame")))
        columns = _string_list(_require(step, "columns"), "columns")
        errors = str(step.get("errors") or "raise")
        if errors not in {"raise", "ignore"}:
            raise OperatorPlanError("drop_columns errors must be raise or ignore")
        if errors == "raise":
            _require_columns(df, columns, "drop_columns")
        frames[_output_alias(step)] = df.drop(columns=columns, errors=errors).copy()
        return []
    if op == "rename_columns":
        df = _get_frame(frames, str(_require(step, "frame")))
        mapping = _string_mapping(_require(step, "columns"), "columns")
        _require_columns(df, list(mapping.keys()), "rename_columns")
        frames[_output_alias(step)] = df.rename(columns=mapping).copy()
        return []
    if op == "filter_rows":
        df = _get_frame(frames, str(_require(step, "frame")))
        conditions = step.get("conditions", [])
        mask = _build_mask(df, conditions, mode=str(step.get("mode") or "all"), frames=frames)
        frames[_output_alias(step)] = df.loc[mask].copy()
        return []
    if op == "sort_rows":
        df = _get_frame(frames, str(_require(step, "frame")))
        by, ascending = _sort_spec(step)
        _require_columns(df, by, "sort_rows")
        frames[_output_alias(step)] = df.sort_values(by=by, ascending=ascending, kind="stable").copy()
        return []
    if op == "top_k":
        df = _get_frame(frames, str(_require(step, "frame")))
        n = int(_require(step, "n"))
        if n < 0:
            raise OperatorPlanError("top_k n must be non-negative")
        mode = str(step.get("mode") or "head")
        if mode in {"head", "top"}:
            out = df.head(n)
        elif mode in {"tail", "bottom", "last"}:
            out = df.tail(n)
        else:
            raise OperatorPlanError("top_k mode must be head/top/tail/bottom/last")
        frames[_output_alias(step)] = out.copy()
        return []
    if op == "deduplicate_rows":
        df = _get_frame(frames, str(_require(step, "frame")))
        subset = step.get("subset")
        subset_columns = _string_list(subset, "subset") if subset is not None else None
        if subset_columns:
            _require_columns(df, subset_columns, "deduplicate_rows")
        keep = str(step.get("keep") or "first")
        if keep not in {"first", "last", "false", "False"}:
            raise OperatorPlanError("deduplicate_rows keep must be first, last, or false")
        keep_arg: str | bool = False if keep.lower() == "false" else keep
        frames[_output_alias(step)] = df.drop_duplicates(subset=subset_columns, keep=keep_arg).copy()
        return []
    if op == "join_tables":
        frames[_output_alias(step)] = _join_tables(frames, step)
        return []
    if op == "groupby_aggregate":
        frames[_output_alias(step)] = _groupby_aggregate(frames, step)
        return []
    if op == "fill_missing":
        frames[_output_alias(step)] = _fill_missing(frames, step)
        return []
    if op == "replace_values":
        frames[_output_alias(step)] = _replace_values(frames, step)
        return []
    if op == "map_values":
        frames[_output_alias(step)] = _map_values(frames, step)
        return []
    if op == "derive_column":
        frames[_output_alias(step)] = _derive_column(frames, step)
        return []
    if op == "concat_tables":
        names = _string_list(_require(step, "frames"), "frames")
        axis = int(step.get("axis", 0))
        if axis not in {0, 1}:
            raise OperatorPlanError("concat_tables axis must be 0 or 1")
        frames[_output_alias(step)] = pd.concat(
            [_get_frame(frames, name) for name in names],
            axis=axis,
            ignore_index=bool(step.get("ignore_index", axis == 0)),
        ).copy()
        return []
    if op == "pivot_table":
        frames[_output_alias(step)] = _pivot_table(frames, step)
        return []
    if op == "melt_table":
        frames[_output_alias(step)] = _melt_table(frames, step)
        return []
    if op == "transpose_table":
        df = _get_frame(frames, str(_require(step, "frame")))
        out = df.transpose()
        if bool(step.get("reset_index", True)):
            out = out.reset_index()
        frames[_output_alias(step)] = out.copy()
        return []
    if op == "sort_columns":
        df = _get_frame(frames, str(_require(step, "frame")))
        mode = str(step.get("mode") or "alphabetical")
        if "columns" in step:
            columns = _string_list(step["columns"], "columns")
            _require_columns(df, columns, "sort_columns")
        elif mode in {"alphabetical", "alpha"}:
            columns = sorted([str(column) for column in df.columns])
        else:
            raise OperatorPlanError("sort_columns requires columns or mode=alphabetical")
        frames[_output_alias(step)] = df.loc[:, columns].copy()
        return []
    if op == "validate_frame":
        _validate_frame(frames, step)
        return []
    raise OperatorPlanError(f"Unsupported operator: {op}")


def _read_table(path: Path, step: dict[str, Any]) -> pd.DataFrame:
    suffix = path.suffix.lower()
    if suffix not in SUPPORTED_READ_SUFFIXES:
        raise OperatorPlanError(f"Unsupported input suffix: {suffix}")
    if suffix == ".csv":
        return pd.read_csv(path)
    if suffix == ".tsv":
        return pd.read_csv(path, sep="\t")
    if suffix in {".xlsx", ".xls"}:
        return pd.read_excel(path, sheet_name=step.get("sheet_name", 0))
    if suffix == ".json":
        return pd.read_json(path)
    if suffix == ".jsonl":
        return pd.read_json(path, lines=True)
    raise OperatorPlanError(f"Unsupported input suffix: {suffix}")


def _write_table(df: pd.DataFrame, output_root: Path, file_name: str, step: dict[str, Any]) -> Path:
    path = _safe_path(output_root, file_name, for_output=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    suffix = path.suffix.lower()
    if suffix not in SUPPORTED_WRITE_SUFFIXES:
        raise OperatorPlanError(f"Unsupported output suffix: {suffix}")
    if suffix == ".csv":
        df.to_csv(path, index=bool(step.get("index", False)))
    elif suffix == ".tsv":
        df.to_csv(path, sep="\t", index=bool(step.get("index", False)))
    elif suffix in {".xlsx", ".xls"}:
        df.to_excel(path, index=bool(step.get("index", False)))
    elif suffix == ".json":
        df.to_json(path, orient=str(step.get("orient") or "records"), force_ascii=False)
    elif suffix == ".jsonl":
        df.to_json(path, orient="records", lines=True, force_ascii=False)
    return path


def _join_tables(frames: dict[str, pd.DataFrame], step: dict[str, Any]) -> pd.DataFrame:
    left = _get_frame(frames, str(_require(step, "left"))).copy()
    right = _get_frame(frames, str(_require(step, "right"))).copy()
    how = str(step.get("how") or "inner").lower()
    if how not in {"inner", "left", "right", "outer"}:
        raise OperatorPlanError("join_tables how must be inner, left, right, or outer")

    on = step.get("on")
    left_on = step.get("left_on")
    right_on = step.get("right_on")
    if on is not None:
        keys = _string_list(on, "on")
        _require_columns(left, keys, "join left")
        _require_columns(right, keys, "join right")
        merge_kwargs = {"on": keys}
        if step.get("coerce_key_types", True):
            _coerce_join_key_types(left, right, keys, keys)
    else:
        left_keys = _string_list(left_on, "left_on")
        right_keys = _string_list(right_on, "right_on")
        if len(left_keys) != len(right_keys):
            raise OperatorPlanError("left_on and right_on must have the same length")
        _require_columns(left, left_keys, "join left")
        _require_columns(right, right_keys, "join right")
        merge_kwargs = {"left_on": left_keys, "right_on": right_keys}
        if step.get("coerce_key_types", True):
            _coerce_join_key_types(left, right, left_keys, right_keys)

    validate = step.get("validate")
    if validate:
        validate = str(validate)
    suffixes = step.get("suffixes", ["_left", "_right"])
    if not isinstance(suffixes, list) or len(suffixes) != 2:
        raise OperatorPlanError("join_tables suffixes must be a two-item list")

    out = pd.merge(
        left,
        right,
        how=how,
        validate=validate,
        suffixes=(str(suffixes[0]), str(suffixes[1])),
        **merge_kwargs,
    )
    _validate_join_bounds(left, right, out, how=how, step=step, merge_kwargs=merge_kwargs)
    return out


def _validate_join_bounds(
    left: pd.DataFrame,
    right: pd.DataFrame,
    out: pd.DataFrame,
    *,
    how: str,
    step: dict[str, Any],
    merge_kwargs: dict[str, Any],
) -> None:
    if len(out) > len(left) * len(right):
        raise OperatorPlanError("JOIN_CARTESIAN_BOUND_EXCEEDED")
    if how == "left" and len(out) < len(left):
        raise OperatorPlanError("LEFT_JOIN_ROW_COUNT_TOO_LOW")

    left_unique = bool(step.get("left_key_unique", False))
    right_unique = bool(step.get("right_key_unique", False))
    validate = str(step.get("validate") or "")
    left_unique = left_unique or validate in {"one_to_one", "one_to_many"}
    right_unique = right_unique or validate in {"one_to_one", "many_to_one"}

    if right_unique and how == "left" and len(out) != len(left):
        raise OperatorPlanError("LEFT_JOIN_UNIQUE_RIGHT_ROW_COUNT_MISMATCH")
    if how == "inner" and (left_unique or right_unique) and len(out) > min(len(left), len(right)):
        raise OperatorPlanError("INNER_JOIN_UNIQUE_KEY_BOUND_EXCEEDED")

    if step.get("check_key_uniqueness"):
        left_keys = merge_kwargs.get("on") or merge_kwargs.get("left_on")
        right_keys = merge_kwargs.get("on") or merge_kwargs.get("right_on")
        if left_unique and left.duplicated(subset=left_keys).any():
            raise OperatorPlanError("LEFT_KEY_NOT_UNIQUE")
        if right_unique and right.duplicated(subset=right_keys).any():
            raise OperatorPlanError("RIGHT_KEY_NOT_UNIQUE")


def _coerce_join_key_types(
    left: pd.DataFrame,
    right: pd.DataFrame,
    left_keys: list[str],
    right_keys: list[str],
) -> None:
    for left_key, right_key in zip(left_keys, right_keys):
        if str(left[left_key].dtype) == str(right[right_key].dtype):
            continue
        left[left_key] = _normalize_join_key_series(left[left_key])
        right[right_key] = _normalize_join_key_series(right[right_key])


def _normalize_join_key_series(series: pd.Series) -> pd.Series:
    def normalize(value: Any) -> Any:
        if pd.isna(value):
            return value
        if isinstance(value, float) and value.is_integer():
            return str(int(value))
        return str(value).strip()

    return series.map(normalize)


def _groupby_aggregate(frames: dict[str, pd.DataFrame], step: dict[str, Any]) -> pd.DataFrame:
    df = _get_frame(frames, str(_require(step, "frame")))
    raw_group_by = step.get("group_by", step.get("by", []))
    group_by = [] if raw_group_by in (None, "", []) else _string_list(raw_group_by, "group_by")
    if group_by:
        _require_columns(df, group_by, "groupby_aggregate")
    aggs = step.get("aggregations")
    if not isinstance(aggs, list) or not aggs:
        raise OperatorPlanError("groupby_aggregate requires non-empty aggregations")

    named_aggs: dict[str, tuple[str, str]] = {}
    size_outputs: list[str] = []
    for item in aggs:
        if not isinstance(item, dict):
            raise OperatorPlanError("Each aggregation must be an object")
        agg = str(item.get("agg") or "").lower()
        if agg == "avg":
            agg = "mean"
        if agg not in AGGREGATIONS:
            raise OperatorPlanError(f"Unsupported aggregation: {agg}")
        out_name = str(item.get("as") or (agg if agg == "size" else f"{agg}_{item.get('source')}"))
        if agg == "size":
            size_outputs.append(out_name)
            continue
        source = str(_require(item, "source"))
        _require_columns(df, [source], "groupby_aggregate source")
        named_aggs[out_name] = (source, agg)

    if not group_by:
        row: dict[str, Any] = {}
        for out_name in size_outputs:
            row[out_name] = len(df)
        for out_name, (source, agg) in named_aggs.items():
            if agg == "count":
                row[out_name] = df[source].count()
            elif agg in {"sum", "mean", "min", "max", "median"}:
                row[out_name] = getattr(pd.to_numeric(df[source], errors="coerce"), agg)()
            elif agg == "nunique":
                row[out_name] = df[source].nunique(dropna=True)
            elif agg == "first":
                row[out_name] = df[source].iloc[0] if len(df) else np.nan
            elif agg == "last":
                row[out_name] = df[source].iloc[-1] if len(df) else np.nan
            else:
                raise OperatorPlanError(f"Unsupported global aggregation: {agg}")
        return pd.DataFrame([row])

    grouped = df.groupby(group_by, dropna=bool(step.get("dropna", False)))
    if named_aggs:
        out = grouped.agg(**named_aggs).reset_index()
    else:
        out = grouped.size().reset_index(name=size_outputs[0])
    for out_name in size_outputs:
        if out_name not in out.columns:
            out[out_name] = grouped.size().to_numpy()
    return out


def _fill_missing(frames: dict[str, pd.DataFrame], step: dict[str, Any]) -> pd.DataFrame:
    df = _get_frame(frames, str(_require(step, "frame"))).copy()
    columns = _string_list(step.get("columns", step.get("column")), "columns")
    _require_columns(df, columns, "fill_missing")
    method = step.get("method")
    if method:
        method = str(method)
        if method not in {"ffill", "bfill", "mean", "median", "mode"}:
            raise OperatorPlanError("fill_missing method must be ffill, bfill, mean, median, or mode")
        group_by = step.get("group_by")
        if method in {"ffill", "bfill"} and group_by:
            groups = _string_list(group_by, "group_by")
            _require_columns(df, groups, "fill_missing group_by")
            fill_func = "ffill" if method == "ffill" else "bfill"
            df[columns] = df.groupby(groups, dropna=False)[columns].transform(lambda s: getattr(s, fill_func)())
        elif method in {"ffill", "bfill"}:
            df[columns] = df[columns].ffill() if method == "ffill" else df[columns].bfill()
        elif group_by:
            groups = _string_list(group_by, "group_by")
            _require_columns(df, groups, "fill_missing group_by")
            for column in columns:
                if method == "mean":
                    values = df.groupby(groups, dropna=False)[column].transform(lambda s: pd.to_numeric(s, errors="coerce").mean())
                elif method == "median":
                    values = df.groupby(groups, dropna=False)[column].transform(lambda s: pd.to_numeric(s, errors="coerce").median())
                else:
                    values = df.groupby(groups, dropna=False)[column].transform(_mode_or_nan)
                df[column] = df[column].fillna(values)
        else:
            for column in columns:
                if method == "mean":
                    value = pd.to_numeric(df[column], errors="coerce").mean()
                elif method == "median":
                    value = pd.to_numeric(df[column], errors="coerce").median()
                else:
                    value = _mode_or_nan(df[column])
                df[column] = df[column].fillna(value)
    else:
        value = step.get("value")
        for column in columns:
            df[column] = df[column].fillna(value)
    return df


def _replace_values(frames: dict[str, pd.DataFrame], step: dict[str, Any]) -> pd.DataFrame:
    df = _get_frame(frames, str(_require(step, "frame"))).copy()
    source_column = step.get("source_column")
    target_column = step.get("target_column")
    columns = _string_list(step.get("columns", step.get("column", source_column)), "columns")
    _require_columns(df, columns, "replace_values")
    mapping = step.get("mapping")
    if mapping is None and "replacements" in step:
        replacements = step["replacements"]
        if isinstance(replacements, list):
            mapping = {item.get("from"): item.get("to") for item in replacements if isinstance(item, dict)}
        elif isinstance(replacements, dict):
            mapping = replacements
    if mapping is not None:
        if not isinstance(mapping, dict):
            raise OperatorPlanError("replace_values mapping must be an object")
        for column in columns:
            replaced = df[column].replace(mapping)
            df[str(target_column)] = replaced if target_column else replaced
            if not target_column:
                df[column] = replaced

    contains = step.get("contains")
    if contains:
        if not isinstance(contains, list):
            raise OperatorPlanError("replace_values contains must be a list")
        for rule in contains:
            if not isinstance(rule, dict):
                raise OperatorPlanError("contains rule must be an object")
            needle = str(_require(rule, "pattern"))
            value = rule.get("value")
            case = bool(rule.get("case", False))
            for column in columns:
                mask = df[column].astype(str).str.contains(needle, case=case, regex=bool(rule.get("regex", False)), na=False)
                output_column = str(target_column) if target_column else column
                if output_column not in df.columns:
                    df[output_column] = df[column]
                df.loc[mask, output_column] = value
    return df


def _map_values(frames: dict[str, pd.DataFrame], step: dict[str, Any]) -> pd.DataFrame:
    df = _get_frame(frames, str(_require(step, "frame"))).copy()
    source = str(_require(step, "source_column"))
    target = str(_require(step, "target_column"))
    _require_columns(df, [source], "map_values source")

    if "mapping" in step:
        mapping = step["mapping"]
        if not isinstance(mapping, dict):
            raise OperatorPlanError("map_values mapping must be an object")
    else:
        mapping_frame = _get_frame(frames, str(_require(step, "mapping_frame")))
        key = str(_require(step, "mapping_key"))
        value = str(_require(step, "mapping_value"))
        _require_columns(mapping_frame, [key, value], "map_values mapping frame")
        mapping = dict(zip(mapping_frame[key], mapping_frame[value]))

    mapped = df[source].map(mapping)
    default = step.get("default", None)
    if step.get("keep_source_when_missing", False):
        mapped = mapped.fillna(df[source])
    elif "default" in step:
        mapped = mapped.fillna(default)
    df[target] = mapped
    return df


def _derive_column(frames: dict[str, pd.DataFrame], step: dict[str, Any]) -> pd.DataFrame:
    df = _get_frame(frames, str(_require(step, "frame"))).copy()
    operation = str(_require(step, "operation"))
    target = str(_require(step, "target_column"))

    if operation == "copy":
        source = str(_require(step, "source_column"))
        _require_columns(df, [source], "derive_column copy")
        df[target] = df[source]
    elif operation == "constant":
        df[target] = step.get("value")
    elif operation == "concat":
        columns = _string_list(step.get("columns", step.get("source_columns")), "columns")
        _require_columns(df, columns, "derive_column concat")
        sep = str(step.get("separator", ""))
        skip_na = bool(step.get("skip_na", True))
        df[target] = df[columns].apply(lambda row: _concat_row(row, sep=sep, skip_na=skip_na), axis=1)
    elif operation == "template":
        template = str(_require(step, "template"))
        columns = _extract_template_fields(template)
        _require_columns(df, columns, "derive_column template")
        df[target] = df.apply(lambda row: _render_template(template, row), axis=1)
    elif operation == "conditional_template":
        primary = str(_require(step, "primary_column"))
        secondary = str(_require(step, "secondary_column"))
        template = str(_require(step, "template"))
        fallback_template = str(step.get("fallback_template") or "{" + primary + "}")
        _require_columns(df, [primary, secondary], "derive_column conditional_template")
        secondary_present = df[secondary].notna() & (df[secondary].astype(str).str.strip() != "")
        templated = df.apply(lambda row: _render_template(template, row), axis=1)
        fallback = df.apply(lambda row: _render_template(fallback_template, row), axis=1)
        df[target] = np.where(secondary_present, templated, fallback)
    elif operation == "coalesce":
        columns = _string_list(_require(step, "columns"), "columns")
        _require_columns(df, columns, "derive_column coalesce")
        out = pd.Series(step.get("default"), index=df.index, dtype="object")
        for column in reversed(columns):
            values = df[column]
            present = values.notna() & (values.astype(str).str.strip() != "")
            out = out.where(~present, values)
        df[target] = out
    elif operation == "split_part":
        source = str(_require(step, "source_column"))
        separator = str(step.get("separator", step.get("delimiter")))
        if not separator or separator == "None":
            raise OperatorPlanError("split_part requires separator or delimiter")
        index = _part_index(step.get("index", step.get("part", 0)))
        _require_columns(df, [source], "derive_column split_part")
        df[target] = df[source].astype(str).str.split(separator, regex=bool(step.get("regex", False))).str[index]
    elif operation == "regex_extract":
        source = str(_require(step, "source_column"))
        pattern = str(_require(step, "pattern"))
        group = int(step.get("group", 0))
        _require_columns(df, [source], "derive_column regex_extract")
        extracted = df[source].astype(str).str.extract(pattern, expand=True)
        column_index = group - 1 if group > 0 else 0
        if column_index >= len(extracted.columns):
            raise OperatorPlanError("regex_extract group out of range")
        df[target] = extracted.iloc[:, column_index]
    elif operation == "datetime_component":
        source = str(_require(step, "source_column"))
        component = step.get("component")
        if component is None:
            lowered_target = target.lower()
            if "year" in lowered_target:
                component = "year"
            elif "month" in lowered_target:
                component = "month"
            elif "day" in lowered_target:
                component = "day"
            else:
                component = "date"
        component = str(component)
        _require_columns(df, [source], "derive_column datetime_component")
        dt = pd.to_datetime(df[source], errors="coerce", format=_pandas_datetime_format(step.get("format")))
        if component in {"format", "formatted", "strftime"}:
            output_format = _pandas_datetime_format(step.get("output_format") or step.get("format") or "%Y-%m-%d")
            df[target] = dt.dt.strftime(output_format)
        elif component == "year":
            df[target] = dt.dt.year
        elif component == "month":
            df[target] = dt.dt.month
        elif component == "day":
            df[target] = dt.dt.day
        elif component == "date":
            df[target] = dt.dt.date.astype(str)
        elif component == "weekday":
            df[target] = dt.dt.weekday
        else:
            raise OperatorPlanError(f"Unsupported datetime component: {component}")
    elif operation in {"lower", "upper", "title", "strip"}:
        source = str(_require(step, "source_column"))
        _require_columns(df, [source], "derive_column string")
        series = df[source].astype(str)
        df[target] = getattr(series.str, operation)()
    elif operation == "astype":
        source = str(_require(step, "source_column"))
        dtype = str(_require(step, "dtype"))
        _require_columns(df, [source], "derive_column astype")
        df[target] = _astype_series(df[source], dtype)
    elif operation == "round":
        source = str(_require(step, "source_column"))
        decimals = int(step.get("decimals", 0))
        _require_columns(df, [source], "derive_column round")
        df[target] = pd.to_numeric(df[source], errors="coerce").round(decimals)
    elif operation == "arithmetic":
        df[target] = _arithmetic(df, step)
        if "decimals" in step:
            df[target] = df[target].round(int(step["decimals"]))
    elif operation in {"row_sum", "row_mean"}:
        columns = _string_list(step.get("columns", step.get("source_columns")), "columns")
        _require_columns(df, columns, f"derive_column {operation}")
        numeric = df[columns].apply(pd.to_numeric, errors="coerce")
        if operation == "row_sum":
            df[target] = numeric.sum(axis=1, skipna=bool(step.get("skipna", True)))
        else:
            df[target] = numeric.mean(axis=1, skipna=bool(step.get("skipna", True)))
    elif operation == "minmax_normalize":
        source = str(_require(step, "source_column"))
        _require_columns(df, [source], "derive_column minmax")
        values = pd.to_numeric(df[source], errors="coerce")
        src_min = step.get("source_min", values.min(skipna=True))
        src_max = step.get("source_max", values.max(skipna=True))
        dst = step.get("range", [0, 1])
        if not isinstance(dst, list) or len(dst) != 2:
            raise OperatorPlanError("minmax_normalize range must have two values")
        denom = float(src_max) - float(src_min)
        if denom == 0 or math.isnan(denom):
            df[target] = float(dst[0])
        else:
            df[target] = (values - float(src_min)) / denom * (float(dst[1]) - float(dst[0])) + float(dst[0])
        if "decimals" in step:
            df[target] = df[target].round(int(step["decimals"]))
    elif operation == "zscore":
        source = str(_require(step, "source_column"))
        _require_columns(df, [source], "derive_column zscore")
        values = pd.to_numeric(df[source], errors="coerce")
        mean = values.mean(skipna=True)
        std = values.std(skipna=True, ddof=int(step.get("ddof", 0)))
        if std == 0 or pd.isna(std):
            df[target] = 0.0
        else:
            df[target] = (values - mean) / std
        if "decimals" in step:
            df[target] = df[target].round(int(step["decimals"]))
    elif operation == "case_when":
        df[target] = _case_when(df, step)
    else:
        raise OperatorPlanError(f"Unsupported derive_column operation: {operation}")
    return df


def _pivot_table(frames: dict[str, pd.DataFrame], step: dict[str, Any]) -> pd.DataFrame:
    df = _get_frame(frames, str(_require(step, "frame")))
    index = _string_list(_require(step, "index"), "index")
    columns = _string_list(_require(step, "columns"), "columns")
    values = _string_list(_require(step, "values"), "values")
    _require_columns(df, index + columns + values, "pivot_table")
    aggfunc = str(step.get("aggfunc") or "sum")
    if aggfunc == "avg":
        aggfunc = "mean"
    if aggfunc not in AGGREGATIONS - {"size"}:
        raise OperatorPlanError(f"Unsupported pivot_table aggfunc: {aggfunc}")
    out = pd.pivot_table(
        df,
        index=index,
        columns=columns,
        values=values if len(values) > 1 else values[0],
        aggfunc=aggfunc,
        fill_value=step.get("fill_value"),
    )
    out = out.reset_index()
    out.columns = [_flatten_column_name(column) for column in out.columns]
    return out


def _melt_table(frames: dict[str, pd.DataFrame], step: dict[str, Any]) -> pd.DataFrame:
    df = _get_frame(frames, str(_require(step, "frame")))
    id_vars = _string_list(step.get("id_vars", []), "id_vars")
    value_vars = _string_list(_require(step, "value_vars"), "value_vars")
    _require_columns(df, id_vars + value_vars, "melt_table")
    return df.melt(
        id_vars=id_vars,
        value_vars=value_vars,
        var_name=str(step.get("var_name") or "variable"),
        value_name=str(step.get("value_name") or "value"),
    )


def _validate_frame(frames: dict[str, pd.DataFrame], step: dict[str, Any]) -> None:
    df = _get_frame(frames, str(_require(step, "frame")))
    if "required_columns" in step:
        _require_columns(df, _string_list(step["required_columns"], "required_columns"), "validate_frame")
    if "row_count" in step and len(df) != int(step["row_count"]):
        raise OperatorPlanError("VALIDATE_ROW_COUNT_MISMATCH")
    if "min_rows" in step and len(df) < int(step["min_rows"]):
        raise OperatorPlanError("VALIDATE_MIN_ROWS_FAILED")
    if "max_rows" in step and len(df) > int(step["max_rows"]):
        raise OperatorPlanError("VALIDATE_MAX_ROWS_FAILED")
    unique_keys = step.get("unique_keys")
    if unique_keys:
        keys = _string_list(unique_keys, "unique_keys")
        _require_columns(df, keys, "validate_frame unique_keys")
        if df.duplicated(subset=keys).any():
            raise OperatorPlanError("VALIDATE_UNIQUE_KEYS_FAILED")


def _sort_spec(step: dict[str, Any]) -> tuple[list[str], bool | list[bool]]:
    raw = step.get("by", step.get("columns"))
    if isinstance(raw, list) and raw and all(isinstance(item, dict) for item in raw):
        columns: list[str] = []
        ascending: list[bool] = []
        for item in raw:
            columns.append(str(_require(item, "column")))
            if "ascending" in item:
                ascending.append(bool(item["ascending"]))
            else:
                direction = str(item.get("order", item.get("direction", "asc"))).lower()
                ascending.append(direction not in {"desc", "descending", "-1"})
        return columns, ascending
    return _string_list(raw, "by"), step.get("ascending", True)


def _build_mask(
    df: pd.DataFrame,
    conditions: Any,
    *,
    mode: str = "all",
    frames: dict[str, pd.DataFrame] | None = None,
) -> pd.Series:
    if not isinstance(conditions, list):
        raise OperatorPlanError("conditions must be a list")
    masks = [_condition_mask(df, condition, frames=frames or {}) for condition in conditions]
    if not masks:
        return pd.Series(True, index=df.index)
    if mode == "all":
        out = masks[0]
        for mask in masks[1:]:
            out = out & mask
        return out
    if mode == "any":
        out = masks[0]
        for mask in masks[1:]:
            out = out | mask
        return out
    raise OperatorPlanError("mode must be all or any")


def _condition_mask(
    df: pd.DataFrame,
    condition: Any,
    *,
    frames: dict[str, pd.DataFrame] | None = None,
) -> pd.Series:
    if not isinstance(condition, dict):
        if isinstance(condition, list):
            return _build_mask(df, condition, mode="all", frames=frames)
        raise OperatorPlanError("condition must be an object")
    if "all" in condition:
        return _build_mask(df, condition["all"], mode="all", frames=frames)
    if "any" in condition:
        return _build_mask(df, condition["any"], mode="any", frames=frames)
    if "not" in condition:
        return ~_condition_mask(df, condition["not"], frames=frames)
    if "and_column" in condition:
        base = {key: value for key, value in condition.items() if not key.startswith("and_")}
        extra = {
            "column": condition["and_column"],
            "op": condition.get("and_op", "eq"),
            "value": condition.get("and_value"),
        }
        return _condition_mask(df, base, frames=frames) & _condition_mask(df, extra, frames=frames)

    column = str(_require(condition, "column"))
    op = str(_require(condition, "op"))
    _require_columns(df, [column], "filter condition")
    series = df[column]
    value = _resolve_value_reference(condition.get("value"), frames or {})

    if op == "eq":
        return series == value
    if op == "ne":
        return series != value
    if op in {"gt", "ge", "lt", "le"}:
        lhs, rhs = _coerce_for_compare(series, value)
        if op == "gt":
            return lhs > rhs
        if op == "ge":
            return lhs >= rhs
        if op == "lt":
            return lhs < rhs
        return lhs <= rhs
    if op == "isin":
        return series.isin(_value_list(value, "value"))
    if op == "notin":
        return ~series.isin(_value_list(value, "value"))
    if op == "contains":
        return series.astype(str).str.contains(
            str(value),
            case=bool(condition.get("case", False)),
            regex=bool(condition.get("regex", False)),
            na=False,
        )
    if op == "startswith":
        return series.astype(str).str.startswith(str(value), na=False)
    if op == "endswith":
        return series.astype(str).str.endswith(str(value), na=False)
    if op == "matches_regex":
        return series.astype(str).str.contains(str(value), case=bool(condition.get("case", True)), regex=True, na=False)
    if op == "isna":
        return series.isna()
    if op == "notna":
        return series.notna()
    if op == "between":
        values = _value_list(value, "value")
        if len(values) != 2:
            raise OperatorPlanError("between value must contain two bounds")
        lhs, low = _coerce_for_compare(series, values[0])
        _, high = _coerce_for_compare(series, values[1])
        return lhs.between(low, high, inclusive=str(condition.get("inclusive") or "both"))
    raise OperatorPlanError(f"Unsupported predicate op: {op}")


def _case_when(df: pd.DataFrame, step: dict[str, Any]) -> pd.Series:
    cases = step.get("cases")
    if cases is None and "conditions" in step:
        source_column = step.get("source_column")
        converted_cases: list[dict[str, Any]] = []
        for condition in step.get("conditions") or []:
            if not isinstance(condition, dict):
                raise OperatorPlanError("case_when condition must be an object")
            if "when" in condition:
                when = condition["when"]
            elif "if" in condition:
                when = condition["if"]
            elif source_column:
                when = {
                    "column": str(source_column),
                    "op": condition.get("op"),
                    "value": condition.get("value"),
                }
            else:
                when = {
                    key: value
                    for key, value in condition.items()
                    if key not in {"then", "else", "default", "default_value", "result"}
                }
            converted_cases.append({"when": when, "value": condition.get("then", condition.get("result", condition.get("value")))})
        cases = converted_cases
    if not isinstance(cases, list) or not cases:
        raise OperatorPlanError("case_when requires non-empty cases")
    default = step.get("default", step.get("else", step.get("default_value")))
    out = pd.Series(default, index=df.index, dtype="object")
    for case in cases:
        if not isinstance(case, dict):
            raise OperatorPlanError("case_when case must be an object")
        mask = _condition_mask(df, _require(case, "when"), frames={})
        out.loc[mask] = case.get("value")
    return out


def _arithmetic(df: pd.DataFrame, step: dict[str, Any]) -> pd.Series:
    operator = str(_require(step, "operator")).strip().lower()
    left_term = step.get("left", {"column": step.get("source_column", step.get("left_column"))})
    right_term = step.get("right", {"column": step.get("other_column", step.get("right_column"))})
    if isinstance(left_term, dict) and left_term.get("column") is None:
        raise OperatorPlanError("arithmetic requires left or source_column")
    if isinstance(right_term, dict) and right_term.get("column") is None:
        raise OperatorPlanError("arithmetic requires right or other_column")
    left = _term_value(df, left_term)
    right = _term_value(df, right_term)
    if operator in {"add", "+"}:
        return left + right
    if operator in {"sub", "subtract", "-"}:
        return left - right
    if operator in {"mul", "multiply", "*"}:
        return left * right
    if operator in {"div", "divide", "/", "ratio"}:
        return left / right.replace(0, np.nan) if isinstance(right, pd.Series) else left / (np.nan if right == 0 else right)
    raise OperatorPlanError(f"Unsupported arithmetic operator: {operator}")


def _part_index(value: Any) -> int:
    if isinstance(value, str):
        lowered = value.strip().lower()
        aliases = {
            "first": 0,
            "1st": 0,
            "second": 1,
            "2nd": 1,
            "third": 2,
            "3rd": 2,
            "last": -1,
        }
        if lowered in aliases:
            return aliases[lowered]
    return int(value)


def _term_value(df: pd.DataFrame, term: Any) -> pd.Series | float:
    if isinstance(term, dict) and "column" in term:
        column = str(term["column"])
        _require_columns(df, [column], "arithmetic")
        return pd.to_numeric(df[column], errors="coerce")
    if isinstance(term, (int, float)):
        return float(term)
    raise OperatorPlanError("arithmetic terms must be numbers or {'column': name}")


def _astype_series(series: pd.Series, dtype: str) -> pd.Series:
    if dtype in {"str", "string"}:
        return series.astype(str)
    if dtype in {"int", "integer"}:
        return pd.to_numeric(series, errors="coerce").astype("Int64")
    if dtype in {"float", "number", "numeric"}:
        return pd.to_numeric(series, errors="coerce")
    if dtype in {"datetime", "date"}:
        return pd.to_datetime(series, errors="coerce")
    raise OperatorPlanError(f"Unsupported astype dtype: {dtype}")


def _pandas_datetime_format(value: Any) -> str | None:
    if not value:
        return None
    fmt = str(value)
    fmt = fmt.replace("HH:MM:SS", "%H:%M:%S")
    replacements = {
        "YYYY": "%Y",
        "YY": "%y",
        "MM": "%m",
        "DD": "%d",
        "HH": "%H",
        "SS": "%S",
    }
    for src, dst in replacements.items():
        fmt = fmt.replace(src, dst)
    return fmt


def _mode_or_nan(series: pd.Series) -> Any:
    mode = series.dropna().mode()
    if mode.empty:
        return np.nan
    return mode.iloc[0]


def _concat_row(row: pd.Series, *, sep: str, skip_na: bool) -> str:
    values: list[str] = []
    for value in row.tolist():
        if skip_na and pd.isna(value):
            continue
        values.append("" if pd.isna(value) else str(value))
    return sep.join(values)


def _coerce_for_compare(series: pd.Series, value: Any) -> tuple[pd.Series, Any]:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return pd.to_numeric(series, errors="coerce"), value
    return series, value


def _safe_path(root: Path, value: str, *, for_output: bool) -> Path:
    candidate = Path(value)
    if candidate.is_absolute():
        raise OperatorPlanError("Absolute paths are not allowed")
    lowered_parts = [part.lower() for part in candidate.parts]
    for part in lowered_parts:
        normalized = part.replace("-", "_")
        if normalized in FORBIDDEN_PATH_TOKENS or any(token in normalized for token in FORBIDDEN_PATH_TOKENS):
            raise OperatorPlanError(f"Forbidden path token: {part}")
    resolved = (root / candidate).resolve()
    try:
        resolved.relative_to(root)
    except ValueError as exc:
        raise OperatorPlanError("Path escapes allowed directory") from exc
    if not for_output and not resolved.exists():
        raise OperatorPlanError(f"Input file does not exist: {value}")
    return resolved


def _get_frame(frames: dict[str, pd.DataFrame], name: str) -> pd.DataFrame:
    if name not in frames:
        raise OperatorPlanError(f"Unknown frame: {name}")
    return frames[name]


def _output_alias(step: dict[str, Any]) -> str:
    return _require_alias(step.get("as", step.get("frame")))


def _require_alias(value: Any) -> str:
    alias = str(value or "").strip()
    if not alias:
        raise OperatorPlanError("Missing frame alias")
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,80}", alias):
        raise OperatorPlanError(f"Unsafe frame alias: {alias}")
    return alias


def _require(step: dict[str, Any], key: str) -> Any:
    if key not in step:
        raise OperatorPlanError(f"Missing required key: {key}")
    return step[key]


def _require_columns(df: pd.DataFrame, columns: list[str], context: str) -> None:
    missing = [column for column in columns if column not in df.columns]
    if missing:
        raise OperatorPlanError(f"{context} missing columns: {missing}; available={list(df.columns)}")


def _string_list(value: Any, name: str) -> list[str]:
    if isinstance(value, str):
        return [value]
    if not isinstance(value, list):
        raise OperatorPlanError(f"{name} must be a string or list of strings")
    result = [str(item) for item in value if str(item)]
    if not result:
        raise OperatorPlanError(f"{name} must not be empty")
    return result


def _value_list(value: Any, name: str) -> list[Any]:
    if isinstance(value, pd.Series):
        return value.dropna().tolist()
    if isinstance(value, str):
        return [value]
    if not isinstance(value, list):
        return [value]
    return value


def _resolve_value_reference(value: Any, frames: dict[str, pd.DataFrame]) -> Any:
    if isinstance(value, list):
        return [_resolve_value_reference(item, frames) for item in value]
    if not isinstance(value, str):
        return value
    if value in frames:
        frame = frames[value]
        if frame.shape[1] != 1:
            raise OperatorPlanError(f"Frame reference {value} must have exactly one column")
        return frame.iloc[:, 0].dropna().tolist()
    if "." in value:
        frame_name, column = value.split(".", 1)
        if frame_name in frames:
            frame = frames[frame_name]
            _require_columns(frame, [column], "value reference")
            series = frame[column].dropna()
            if len(series) == 1:
                return series.iloc[0]
            return series.tolist()
    return value


def _string_mapping(value: Any, name: str) -> dict[str, str]:
    if not isinstance(value, dict):
        raise OperatorPlanError(f"{name} must be an object")
    return {str(key): str(item) for key, item in value.items()}


def _extract_template_fields(template: str) -> list[str]:
    fields: set[str] = set()
    for raw in re.findall(r"{([^{}]+)}", template):
        fields.add(raw.split(":", 1)[0])
    return sorted(fields)


def _render_template(template: str, row: pd.Series) -> str:
    def replace(match: re.Match[str]) -> str:
        raw = match.group(1)
        column, _, fmt = raw.partition(":")
        if column not in row.index:
            raise OperatorPlanError(f"Template references missing column: {column}")
        value = row[column]
        if pd.isna(value):
            return ""
        if fmt:
            try:
                return ("{:" + fmt + "}").format(value)
            except Exception:
                try:
                    numeric = pd.to_numeric(pd.Series([value]), errors="raise").iloc[0]
                    return ("{:" + fmt + "}").format(numeric)
                except Exception as exc:
                    raise OperatorPlanError(f"Template format failed for column {column}: {fmt}") from exc
        return str(value)

    return re.sub(r"{([^{}]+)}", replace, template)


class _SafeRecord(dict):
    def __init__(self, row: pd.Series) -> None:
        super().__init__((str(key), "" if pd.isna(value) else value) for key, value in row.items())

    def __missing__(self, key: str) -> str:
        raise OperatorPlanError(f"Template references missing column: {key}")


def _flatten_column_name(column: Any) -> str:
    if isinstance(column, tuple):
        return "_".join(str(part) for part in column if str(part))
    return str(column)


def _enforce_frame_limits(frames: dict[str, pd.DataFrame], *, max_rows: int) -> None:
    for name, df in frames.items():
        if len(df) > max_rows:
            raise OperatorPlanError(f"Frame {name} exceeds max_rows={max_rows}")


def _summarize_frame(df: pd.DataFrame) -> dict[str, Any]:
    return {
        "rows": int(df.shape[0]),
        "cols": int(df.shape[1]),
        "columns": [str(column) for column in df.columns],
    }


def _dedupe_preserve(values: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for value in values:
        if value in seen:
            continue
        seen.add(value)
        result.append(value)
    return result
