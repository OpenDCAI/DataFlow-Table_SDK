"""Neutral structured representation of an extracted table, plus renderers.

Why this exists
---------------
Image table extraction used to go straight to a Markdown table, which is a
*lossy* intermediate: it cannot represent merged/spanning cells, nested
headers, or multiple blocks — so complex forms came out mangled and the only
output was a flat CSV.

Instead the vision layer now emits a neutral grid representation::

    {
      "title": str,                  # optional caption / form title
      "n_rows": int,
      "n_cols": int,
      "cells": [
        {"row": 0, "col": 0, "text": "企业名称", "rowspan": 1, "colspan": 9},
        ...
      ],
    }

`cells` is sparse: only the top-left anchor of a merged region is listed, with
its `rowspan`/`colspan`. Empty cells may be omitted entirely. From this single
representation we can render to whatever the caller wants — CSV (flattened),
Excel (with real merged cells), Markdown (flattened), or hand back rows/columns
for downstream tabular consumers. The output format is chosen at the *last*
step, not locked in at extraction time.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


def _coerce_int(value: Any, default: int = 1) -> int:
    try:
        n = int(value)
        return n if n > 0 else default
    except Exception:
        return default


def normalize_table(table: Dict[str, Any]) -> Dict[str, Any]:
    """Validate/normalize a raw table dict; fill n_rows/n_cols if missing."""
    raw_cells = table.get("cells") or []
    cells: List[Dict[str, Any]] = []
    max_row = 0
    max_col = 0
    for c in raw_cells:
        if not isinstance(c, dict):
            continue
        try:
            row = int(c.get("row", 0))
            col = int(c.get("col", 0))
        except Exception:
            continue
        if row < 0 or col < 0:
            continue
        rowspan = _coerce_int(c.get("rowspan", 1))
        colspan = _coerce_int(c.get("colspan", 1))
        text = c.get("text", "")
        text = "" if text is None else str(text)
        cells.append(
            {"row": row, "col": col, "text": text, "rowspan": rowspan, "colspan": colspan}
        )
        max_row = max(max_row, row + rowspan)
        max_col = max(max_col, col + colspan)
    n_rows = _coerce_int(table.get("n_rows", max_row), max_row or 1)
    n_cols = _coerce_int(table.get("n_cols", max_col), max_col or 1)
    n_rows = max(n_rows, max_row)
    n_cols = max(n_cols, max_col)
    return {
        "title": str(table.get("title") or ""),
        "n_rows": n_rows,
        "n_cols": n_cols,
        "cells": cells,
    }


def to_grid(table: Dict[str, Any]) -> List[List[str]]:
    """Expand the sparse cell list into a dense n_rows × n_cols grid.

    A merged region's text is placed at its anchor; the cells it spans are left
    empty (so a flattened CSV keeps column alignment). This mirrors how a
    spreadsheet shows a merged cell.
    """
    t = normalize_table(table)
    n_rows, n_cols = t["n_rows"], t["n_cols"]
    grid = [["" for _ in range(n_cols)] for _ in range(n_rows)]
    for c in t["cells"]:
        r, col = c["row"], c["col"]
        if 0 <= r < n_rows and 0 <= col < n_cols:
            grid[r][col] = c["text"]
    return grid


def to_rows_columns(table: Dict[str, Any]) -> Tuple[List[str], List[List[str]]]:
    """Return (columns, data_rows) treating the first grid row as the header.

    Used to feed downstream tabular consumers (e.g. the extraction result's
    query_result_data). If there is only one row, it is treated as data with
    positional column names.
    """
    grid = to_grid(table)
    if not grid:
        return [], []
    if len(grid) == 1:
        columns = [f"col_{i+1}" for i in range(len(grid[0]))]
        return columns, [grid[0]]
    return grid[0], grid[1:]


def render_markdown(table: Dict[str, Any]) -> str:
    """Render the grid as a GitHub-flavored Markdown table (flattened)."""
    grid = to_grid(table)
    if not grid:
        return ""
    n_cols = max((len(r) for r in grid), default=0)
    if n_cols == 0:
        return ""

    def _row(cells: List[str]) -> str:
        padded = list(cells) + [""] * (n_cols - len(cells))
        return "| " + " | ".join(c.replace("|", "\\|") for c in padded) + " |"

    lines = [_row(grid[0]), "|" + "|".join(["---"] * n_cols) + "|"]
    for r in grid[1:]:
        lines.append(_row(r))
    return "\n".join(lines)


def render_csv(table: Dict[str, Any], path: Path) -> Path:
    """Write the flattened grid to a CSV file."""
    import csv

    grid = to_grid(table)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh)
        for row in grid:
            writer.writerow(row)
    return path


def render_xlsx(table: Dict[str, Any], path: Path) -> Path:
    """Write to an .xlsx file, preserving merged cells via openpyxl.

    Unlike CSV, this keeps the real merged-cell geometry of the source form, so
    a complex form round-trips faithfully into a spreadsheet.
    """
    from openpyxl import Workbook
    from openpyxl.utils import get_column_letter

    t = normalize_table(table)
    wb = Workbook()
    ws = wb.active
    if t["title"]:
        ws.title = t["title"][:31] or "Sheet1"  # Excel sheet name limit

    for c in t["cells"]:
        r1, c1 = c["row"] + 1, c["col"] + 1  # openpyxl is 1-indexed
        ws.cell(row=r1, column=c1, value=c["text"])
        if c["rowspan"] > 1 or c["colspan"] > 1:
            r2 = r1 + c["rowspan"] - 1
            c2 = c1 + c["colspan"] - 1
            ws.merge_cells(
                start_row=r1, start_column=c1, end_row=r2, end_column=c2
            )

    # Reasonable default column widths.
    for col in range(1, t["n_cols"] + 1):
        ws.column_dimensions[get_column_letter(col)].width = 16

    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(str(path))
    return path


# ---------------------------------------------------------------------------
# Parsing helpers: turn model output (JSON, or fallback Markdown) into a table
# ---------------------------------------------------------------------------

def parse_model_json(text: str) -> Optional[Dict[str, Any]]:
    """Parse a model response into a table dict, tolerating code fences/prose.

    Returns None if no usable JSON object with a ``cells`` list is found.
    """
    if not text:
        return None
    s = text.strip()
    # strip a ```json ... ``` fence if present
    if s.startswith("```"):
        s = re.sub(r"^```[a-zA-Z]*\n?", "", s)
        s = re.sub(r"\n?```$", "", s).strip()
    # try direct parse, then the first {...} block
    candidates = [s]
    brace = re.search(r"\{.*\}", s, re.DOTALL)
    if brace:
        candidates.append(brace.group(0))
    for cand in candidates:
        try:
            obj = json.loads(cand)
        except Exception:
            continue
        if isinstance(obj, dict) and isinstance(obj.get("cells"), list):
            return normalize_table(obj)
    return None


def table_from_markdown(md: str) -> Optional[Dict[str, Any]]:
    """Fallback: build a table dict from a flat Markdown table.

    Used when the model returns Markdown instead of JSON. No merge info is
    available, so every cell is 1×1.
    """
    if not md:
        return None
    text = md.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\n?", "", text)
        text = re.sub(r"\n?```$", "", text).strip()
    rows: List[List[str]] = []
    for line in text.splitlines():
        line = line.strip()
        if not line or "|" not in line:
            continue
        cells = [c.strip() for c in line.strip("|").split("|")]
        if cells and all(set(c) <= set("-: ") and c for c in cells):
            continue
        rows.append(cells)
    if not rows:
        return None
    n_cols = max(len(r) for r in rows)
    out_cells: List[Dict[str, Any]] = []
    for ri, r in enumerate(rows):
        for ci, val in enumerate(r):
            if val:
                out_cells.append(
                    {"row": ri, "col": ci, "text": val, "rowspan": 1, "colspan": 1}
                )
    return normalize_table(
        {"n_rows": len(rows), "n_cols": n_cols, "cells": out_cells}
    )
