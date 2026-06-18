from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pandas as pd
from openpyxl import load_workbook


SUPPORTED_TABULAR_SUFFIXES = {".csv", ".tsv", ".xlsx", ".xlsm"}


def build_artifact_diff(
    *,
    input_files: list[str | Path],
    output_files: list[str | Path],
) -> dict[str, Any]:
    inputs = [_artifact_profile(path) for path in input_files]
    outputs = [_artifact_profile(path) for path in output_files]
    return {
        "schema_version": "p6.artifact_diff.v1",
        "guardrails": {
            "public_artifacts_only": True,
            "reads_eval_or_answer_files": False,
            "model_calls_performed": False,
        },
        "input_count": len(inputs),
        "output_count": len(outputs),
        "inputs": inputs,
        "outputs": outputs,
        "summary": {
            "input_file_names": [item.get("name") for item in inputs],
            "output_file_names": [item.get("name") for item in outputs],
            "input_tabular_count": sum(int(item.get("tabular", False)) for item in inputs),
            "output_tabular_count": sum(int(item.get("tabular", False)) for item in outputs),
            "output_read_error_count": sum(int(bool(item.get("read_error"))) for item in outputs),
            "output_empty_count": sum(int(bool(item.get("empty"))) for item in outputs),
            "total_input_rows": _sum_rows(inputs),
            "total_output_rows": _sum_rows(outputs),
        },
    }


def _artifact_profile(path_item: str | Path) -> dict[str, Any]:
    path = Path(path_item)
    profile: dict[str, Any] = {
        "path": str(path),
        "name": path.name,
        "exists": path.exists(),
        "suffix": path.suffix.lower(),
        "tabular": path.suffix.lower() in SUPPORTED_TABULAR_SUFFIXES,
    }
    if not path.exists():
        profile["read_error"] = "file does not exist"
        return profile
    if not path.is_file():
        profile["read_error"] = "path is not a file"
        return profile
    profile["size_bytes"] = path.stat().st_size
    suffix = path.suffix.lower()
    try:
        if suffix in {".csv", ".tsv"}:
            profile.update(_csv_profile(path, sep="\t" if suffix == ".tsv" else ","))
        elif suffix in {".xlsx", ".xlsm"}:
            profile.update(_xlsx_profile(path))
    except Exception as exc:
        profile["read_error"] = repr(exc)
    return profile


def _csv_profile(path: Path, *, sep: str) -> dict[str, Any]:
    frame = pd.read_csv(path, sep=sep)
    columns = [str(column) for column in frame.columns]
    return {
        "format": "csv" if sep == "," else "tsv",
        "row_count": int(len(frame)),
        "column_count": int(len(columns)),
        "columns": columns,
        "empty": bool(frame.empty),
    }


def _xlsx_profile(path: Path) -> dict[str, Any]:
    workbook = load_workbook(path, read_only=True, data_only=False)
    sheets = []
    total_rows = 0
    for sheet in workbook.worksheets:
        header = []
        if sheet.max_row and sheet.max_column:
            for cell in next(sheet.iter_rows(min_row=1, max_row=1, values_only=True), []):
                header.append("" if cell is None else str(cell))
        row_count = max(int(sheet.max_row or 0) - 1, 0)
        total_rows += row_count
        sheets.append(
            {
                "name": sheet.title,
                "max_row": int(sheet.max_row or 0),
                "max_column": int(sheet.max_column or 0),
                "data_row_count_estimate": row_count,
                "header": header,
            }
        )
    workbook.close()
    return {
        "format": "xlsx",
        "sheet_count": len(sheets),
        "sheets": sheets,
        "row_count": total_rows,
        "empty": all(sheet["max_row"] == 0 or sheet["max_column"] == 0 for sheet in sheets),
    }


def _sum_rows(items: list[dict[str, Any]]) -> int:
    return sum(int(item.get("row_count", 0) or 0) for item in items)


def write_artifact_diff(diff: dict[str, Any], output_path: str | Path) -> str:
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(diff, indent=2, ensure_ascii=False), encoding="utf-8")
    return str(path)
