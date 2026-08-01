from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pandas as pd
from openpyxl import load_workbook

from claude_agent_sdk import create_sdk_mcp_server, tool

from ..runtime.workbook_sheet_roles import SheetRole, classify_sheet_role, formula_shape


def _resolve_workspace_path(path: str, workspace_root: str | Path) -> Path | None:
    """Resolve public workspace paths, including SDK-style /workspace aliases."""
    if not path:
        return None
    root = Path(workspace_root).resolve()
    raw = str(path).strip()
    normalized = raw.replace("\\", "/")
    alias_relative: str | None = None
    for prefix in ("workspace://", "workspace:/", "/workspace/"):
        if normalized.startswith(prefix):
            alias_relative = normalized[len(prefix) :]
            break
    if normalized == "/workspace" or normalized == "workspace:":
        alias_relative = ""
    if alias_relative is not None:
        candidate = (root / alias_relative).resolve()
    else:
        raw_path = Path(raw)
        candidate = raw_path.resolve() if raw_path.is_absolute() else (root / raw_path).resolve()
    try:
        candidate.relative_to(root)
    except Exception:
        return None
    return candidate


def safe_workbook_sheet_preview(
    file_path: str | Path,
    sheet_name: str,
    *,
    rows: int = 8,
    cols: int = 12,
    sheet_role: SheetRole | None = None,
) -> dict[str, Any]:
    """Return values for source sheets and structural cells for isolated roles."""

    workbook = load_workbook(Path(file_path), data_only=False, keep_links=False)
    if sheet_name not in workbook.sheetnames:
        raise KeyError(sheet_name)
    worksheet = workbook[sheet_name]
    role = sheet_role or classify_sheet_role(sheet_name)
    bounded_rows = max(1, min(int(rows), 20))
    bounded_cols = max(1, min(int(cols), 30))
    preview: list[list[Any]] = []
    for row in worksheet.iter_rows(
        min_row=1,
        max_row=bounded_rows,
        min_col=1,
        max_col=bounded_cols,
    ):
        values: list[Any] = []
        for cell in row:
            value = cell.value
            if role.values_accessible:
                values.append(None if value is None else str(value))
            elif value is None:
                values.append(None)
            elif cell.data_type == "f" or (isinstance(value, str) and value.startswith("=")):
                values.append({"kind": "formula", "shape": formula_shape(str(value))})
            else:
                values.append({"kind": "value_masked"})
        preview.append(values)
    return {
        "sheet": sheet_name,
        "sheet_role": role.role,
        "values_accessible": role.values_accessible,
        "max_row": int(worksheet.max_row or 0),
        "max_column": int(worksheet.max_column or 0),
        "preview": preview,
    }


def _load_sheet_role_overrides(workspace_root: str | Path) -> dict[tuple[str, str], SheetRole]:
    report_path = Path(workspace_root).resolve().parent / "sheet_role_isolation_report.json"
    try:
        report = json.loads(report_path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    overrides: dict[tuple[str, str], SheetRole] = {}
    for input_report in report.get("inputs") or []:
        if not isinstance(input_report, dict):
            continue
        local_name = str(input_report.get("local_name") or "").casefold()
        for item in input_report.get("sheets") or []:
            if not isinstance(item, dict) or not local_name:
                continue
            sheet_name = str(item.get("sheet") or "")
            if not sheet_name:
                continue
            overrides[(local_name, sheet_name.casefold())] = SheetRole(
                str(item.get("role") or "source"),
                str(item.get("normalized_name") or ""),
                bool(item.get("values_accessible")),
                str(item.get("role_basis") or "staged_sheet_role_report"),
            )
    return overrides


def build_processing_mcp_server(workspace_root: str | Path):
    root = Path(workspace_root).resolve()
    sheet_role_overrides = _load_sheet_role_overrides(root)

    def _ok(payload: Any) -> dict[str, Any]:
        text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False, default=str)
        return {"content": [{"type": "text", "text": text}]}

    def _err(message: str) -> dict[str, Any]:
        return {"content": [{"type": "text", "text": f"ERROR: {message}"}], "isError": True}

    def _safe_path(path: str) -> Path | None:
        candidate = _resolve_workspace_path(path, root)
        if candidate is None:
            return None
        return candidate if candidate.exists() else None

    def _sheet_role(file_path: Path, sheet_name: str) -> SheetRole:
        return sheet_role_overrides.get(
            (file_path.name.casefold(), sheet_name.casefold()),
            classify_sheet_role(sheet_name),
        )

    def _load_table(path: str, sheet: str | None = None) -> pd.DataFrame | None:
        file_path = _safe_path(path)
        if file_path is None:
            return None
        suffix = file_path.suffix.lower()
        try:
            if suffix == ".csv":
                return pd.read_csv(file_path)
            if suffix == ".tsv":
                return pd.read_csv(file_path, sep="\t")
            if suffix in {".xlsx", ".xlsm", ".xltx", ".xltm"}:
                workbook = load_workbook(file_path, data_only=False, read_only=True, keep_links=False)
                try:
                    selected_sheet = sheet or workbook.sheetnames[0]
                    if _sheet_role(file_path, selected_sheet).is_isolated:
                        return pd.DataFrame()
                finally:
                    workbook.close()
                return pd.read_excel(file_path, sheet_name=sheet or 0)
            if suffix == ".xls":
                return pd.read_excel(file_path, sheet_name=sheet or 0)
            if suffix == ".json":
                return pd.read_json(file_path)
            if suffix in {".jsonl", ".ndjson"}:
                return pd.read_json(file_path, lines=True)
            if suffix == ".parquet":
                return pd.read_parquet(file_path)
        except Exception:
            return None
        return None

    def _frame_summary(df: pd.DataFrame, *, head_rows: int = 5) -> dict[str, Any]:
        columns = []
        for column in df.columns:
            series = df[column]
            record: dict[str, Any] = {
                "name": str(column),
                "dtype": str(series.dtype),
                "non_null": int(series.notna().sum()),
                "nulls": int(series.isna().sum()),
                "unique": int(series.nunique(dropna=True)),
            }
            if pd.api.types.is_numeric_dtype(series):
                record["min"] = None if series.isna().all() else float(series.min())
                record["max"] = None if series.isna().all() else float(series.max())
            columns.append(record)
        return {
            "rows": int(len(df)),
            "columns": columns,
            "head": df.head(head_rows).astype(str).to_dict(orient="records"),
        }

    @tool(
        "list_input_files",
        "List copied public inputs available inside the SDK workspace.",
        {},
    )
    async def list_input_files(args: dict[str, Any]) -> dict[str, Any]:
        del args
        records = []
        for file_path in sorted(root.iterdir()):
            if file_path.is_file():
                records.append(
                    {
                        "name": file_path.name,
                        "suffix": file_path.suffix.lower(),
                        "size_bytes": file_path.stat().st_size,
                    }
                )
        return _ok({"workspace_root": str(root), "files": records})

    @tool(
        "describe_tabular_input",
        "Describe a tabular input file with schema, null counts, unique counts, and a short head preview.",
        {"path": str, "sheet": str},
    )
    async def describe_tabular_input(args: dict[str, Any]) -> dict[str, Any]:
        df = _load_table(str(args.get("path") or ""), str(args.get("sheet") or "") or None)
        if df is None:
            return _err(f"cannot load tabular input: {args.get('path')}")
        return _ok(_frame_summary(df))

    @tool(
        "preview_rows",
        "Preview a small number of rows from a tabular input file.",
        {"path": str, "sheet": str, "rows": int},
    )
    async def preview_rows(args: dict[str, Any]) -> dict[str, Any]:
        rows = max(1, min(int(args.get("rows") or 8), 20))
        df = _load_table(str(args.get("path") or ""), str(args.get("sheet") or "") or None)
        if df is None:
            return _err(f"cannot load tabular input: {args.get('path')}")
        return _ok(
            {
                "rows": int(len(df)),
                "columns": [str(column) for column in df.columns],
                "preview": df.head(rows).astype(str).to_dict(orient="records"),
            }
        )

    @tool(
        "column_stats",
        "Return lightweight statistics for one column.",
        {"path": str, "column": str, "sheet": str},
    )
    async def column_stats(args: dict[str, Any]) -> dict[str, Any]:
        df = _load_table(str(args.get("path") or ""), str(args.get("sheet") or "") or None)
        if df is None:
            return _err(f"cannot load tabular input: {args.get('path')}")
        column = str(args.get("column") or "")
        if column not in df.columns:
            return _err(f"missing column: {column}")
        series = df[column]
        payload: dict[str, Any] = {
            "column": column,
            "dtype": str(series.dtype),
            "rows": int(len(series)),
            "non_null": int(series.notna().sum()),
            "nulls": int(series.isna().sum()),
            "unique": int(series.nunique(dropna=True)),
            "sample_values": [str(value) for value in series.dropna().head(8).tolist()],
        }
        if pd.api.types.is_numeric_dtype(series):
            numeric = pd.to_numeric(series, errors="coerce")
            payload.update(
                {
                    "min": None if numeric.isna().all() else float(numeric.min()),
                    "max": None if numeric.isna().all() else float(numeric.max()),
                    "mean": None if numeric.isna().all() else float(numeric.mean()),
                    "std": None if numeric.isna().all() else float(numeric.std()),
                }
            )
        return _ok(payload)

    @tool(
        "value_counts",
        "Return top-k value counts for one column.",
        {"path": str, "column": str, "sheet": str, "top_k": int},
    )
    async def value_counts(args: dict[str, Any]) -> dict[str, Any]:
        top_k = max(1, min(int(args.get("top_k") or 20), 50))
        df = _load_table(str(args.get("path") or ""), str(args.get("sheet") or "") or None)
        if df is None:
            return _err(f"cannot load tabular input: {args.get('path')}")
        column = str(args.get("column") or "")
        if column not in df.columns:
            return _err(f"missing column: {column}")
        counts = df[column].value_counts(dropna=False).head(top_k)
        return _ok(
            {
                "column": column,
                "rows": [{"value": str(key), "count": int(value)} for key, value in counts.items()],
            }
        )

    @tool(
        "infer_join_keys",
        "Infer likely exact join keys across two tabular inputs using column-name overlap and distinct-value overlap.",
        {"left_path": str, "right_path": str},
    )
    async def infer_join_keys(args: dict[str, Any]) -> dict[str, Any]:
        left = _load_table(str(args.get("left_path") or ""))
        right = _load_table(str(args.get("right_path") or ""))
        if left is None or right is None:
            return _err("cannot load one or both tabular inputs")
        candidates = []
        right_columns = {str(column).strip().lower(): str(column) for column in right.columns}
        for left_column in left.columns:
            left_name = str(left_column)
            normalized = left_name.strip().lower()
            if normalized not in right_columns:
                continue
            right_name = right_columns[normalized]
            left_values = set(left[left_column].dropna().astype(str).head(500).tolist())
            right_values = set(right[right_name].dropna().astype(str).head(500).tolist())
            overlap = len(left_values & right_values)
            score = 1.0 if overlap else 0.5
            candidates.append(
                {
                    "left_column": left_name,
                    "right_column": right_name,
                    "overlap_count": overlap,
                    "score": score,
                }
            )
        candidates.sort(key=lambda item: (-float(item["score"]), -int(item["overlap_count"]), item["left_column"]))
        return _ok({"candidates": candidates[:10]})

    @tool(
        "inspect_workbook",
        "Inspect workbook structure and summarize sheet shapes.",
        {"path": str},
    )
    async def inspect_workbook(args: dict[str, Any]) -> dict[str, Any]:
        file_path = _safe_path(str(args.get("path") or ""))
        if file_path is None or file_path.suffix.lower() not in {".xlsx", ".xlsm", ".xls"}:
            return _err(f"not a workbook input: {args.get('path')}")
        workbook = load_workbook(file_path, data_only=False)
        sheets = []
        for worksheet in workbook.worksheets:
            role = _sheet_role(file_path, worksheet.title)
            sheets.append(
                {
                    "sheet": worksheet.title,
                    "sheet_role": role.role,
                    "values_accessible": role.values_accessible,
                    "max_row": int(worksheet.max_row or 0),
                    "max_column": int(worksheet.max_column or 0),
                }
            )
        return _ok({"path": file_path.name, "sheets": sheets})

    @tool(
        "inspect_sheet",
        "Inspect a workbook sheet and return a compact used-range preview.",
        {"path": str, "sheet": str, "rows": int, "cols": int},
    )
    async def inspect_sheet(args: dict[str, Any]) -> dict[str, Any]:
        file_path = _safe_path(str(args.get("path") or ""))
        if file_path is None:
            return _err(f"missing workbook input: {args.get('path')}")
        sheet_name = str(args.get("sheet") or "")
        workbook = load_workbook(file_path, data_only=False, keep_links=False)
        if sheet_name not in workbook.sheetnames:
            return _err(f"missing sheet: {sheet_name}")
        rows = max(1, min(int(args.get("rows") or 8), 20))
        cols = max(1, min(int(args.get("cols") or 12), 30))
        return _ok(
            safe_workbook_sheet_preview(
                file_path,
                sheet_name,
                rows=rows,
                cols=cols,
                sheet_role=_sheet_role(file_path, sheet_name),
            )
        )

    @tool(
        "formula_cells",
        "List formula-bearing cells from a workbook sheet.",
        {"path": str, "sheet": str, "limit": int},
    )
    async def formula_cells(args: dict[str, Any]) -> dict[str, Any]:
        file_path = _safe_path(str(args.get("path") or ""))
        if file_path is None:
            return _err(f"missing workbook input: {args.get('path')}")
        sheet_name = str(args.get("sheet") or "")
        limit = max(1, min(int(args.get("limit") or 40), 200))
        workbook = load_workbook(file_path, data_only=False)
        if sheet_name not in workbook.sheetnames:
            return _err(f"missing sheet: {sheet_name}")
        worksheet = workbook[sheet_name]
        role = _sheet_role(file_path, sheet_name)
        formulas = []
        for row in worksheet.iter_rows():
            for cell in row:
                if isinstance(cell.value, str) and cell.value.startswith("="):
                    formulas.append(
                        {
                            "cell": cell.coordinate,
                            **(
                                {"formula": cell.value}
                                if role.values_accessible
                                else {"formula_shape": formula_shape(cell.value), "value_masked": True}
                            ),
                        }
                    )
                    if len(formulas) >= limit:
                        return _ok(
                            {
                                "sheet": sheet_name,
                                "sheet_role": role.role,
                                "values_accessible": role.values_accessible,
                                "formula_cells": formulas,
                            }
                        )
        return _ok(
            {
                "sheet": sheet_name,
                "sheet_role": role.role,
                "values_accessible": role.values_accessible,
                "formula_cells": formulas,
            }
        )

    return create_sdk_mcp_server(
        name="table_processing",
        tools=[
            list_input_files,
            describe_tabular_input,
            preview_rows,
            column_stats,
            value_counts,
            infer_join_keys,
            inspect_workbook,
            inspect_sheet,
            formula_cells,
        ],
    )
