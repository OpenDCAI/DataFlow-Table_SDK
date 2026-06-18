from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Callable

import openpyxl


ROOT = Path(__file__).resolve().parents[2]
PROJECT_ROOT = ROOT.parent
DEFAULT_SB_DATA_ROOT = PROJECT_ROOT / "benchmarks" / "SpreadsheetBench_data" / "spreadsheetbench_verified_400"
DEFAULT_EVAL_PATH = PROJECT_ROOT / "benchmarks" / "SpreadsheetBench-main" / "evaluation" / "evaluation.py"

_COMPARE_WORKBOOKS: Callable[..., tuple[bool, str]] | None = None


def _load_compare_workbooks(eval_path: Path = DEFAULT_EVAL_PATH) -> Callable[..., tuple[bool, str]]:
    global _COMPARE_WORKBOOKS
    if _COMPARE_WORKBOOKS is not None:
        return _COMPARE_WORKBOOKS
    if not eval_path.is_file():
        raise FileNotFoundError(f"SpreadsheetBench evaluator not found: {eval_path}")
    namespace: dict[str, Any] = {}
    exec(eval_path.read_text(encoding="utf-8"), namespace)
    compare = namespace.get("compare_workbooks")
    if not callable(compare):
        raise RuntimeError(f"compare_workbooks is not callable in {eval_path}")
    _COMPARE_WORKBOOKS = compare
    return compare


def load_task_meta(task_dir: str | Path) -> dict[str, Any]:
    return json.loads((Path(task_dir) / "task_meta.json").read_text(encoding="utf-8"))


def resolve_golden_workbook(task_dir: str | Path, *, data_root: str | Path = DEFAULT_SB_DATA_ROOT) -> Path:
    task_dir = Path(task_dir)
    meta = load_task_meta(task_dir)
    public_meta = meta.get("spreadsheetbench_public_meta") or {}
    task_id = str(public_meta.get("id") or task_dir.name)
    spreadsheet_path = str(public_meta.get("spreadsheet_path") or f"spreadsheet/{task_id}")
    source_dir = (Path(data_root) / spreadsheet_path).resolve()
    candidates = [
        source_dir / f"1_{task_id}_golden.xlsx",
        source_dir / "golden.xlsx",
        source_dir / f"1_{task_id}_answer.xlsx",
        source_dir / "answer.xlsx",
    ]
    candidates.extend(sorted(source_dir.glob("*_golden.xlsx")))
    candidates.extend(sorted(source_dir.glob("*_answer.xlsx")))
    for path in candidates:
        if path.is_file():
            return path
    raise FileNotFoundError(f"Cannot resolve SpreadsheetBench golden workbook for {task_id} under {source_dir}")


class SpreadsheetBenchOfflineScorer:
    """Official SpreadsheetBench scorer, isolated for post-finalization use only."""

    def __init__(
        self,
        *,
        data_root: str | Path = DEFAULT_SB_DATA_ROOT,
        eval_path: str | Path = DEFAULT_EVAL_PATH,
        enabled: bool = True,
    ) -> None:
        self.data_root = Path(data_root)
        self.eval_path = Path(eval_path)
        self.enabled = enabled

    def score(self, task_dir: str | Path, output_path: str | Path | None, *, finalized: bool) -> dict[str, Any]:
        if not finalized:
            raise ValueError("SpreadsheetBenchOfflineScorer may only run after finalization")
        started = time.time()
        task_dir = Path(task_dir)
        report: dict[str, Any] = {
            "source": "spreadsheetbench_offline_scorer",
            "provider_mode": "oracle",
            "visible_to_runtime": False,
            "used_for_repair": False,
            "task_id": task_dir.name,
            "score": 0.0,
            "success": False,
            "error": None,
            "elapsed_sec": None,
        }
        if not self.enabled:
            report.update({"skipped": True, "skip_reason": "disabled"})
            return report
        if not output_path:
            report.update({"error": "missing output workbook"})
            return report
        output = Path(output_path)
        if not output.is_file():
            report.update({"error": f"missing output workbook: {output}"})
            return report
        try:
            meta = load_task_meta(task_dir)
            public_meta = meta.get("spreadsheetbench_public_meta") or {}
            instruction_type = str(public_meta.get("instruction_type") or "")
            answer_position = str(public_meta.get("answer_position") or "")
            golden = resolve_golden_workbook(task_dir, data_root=self.data_root)
            compare = _load_compare_workbooks(self.eval_path)
            ok, message = compare(str(golden), str(output), instruction_type, answer_position)
            report.update(
                {
                    "score": 1.0 if ok else 0.0,
                    "success": bool(ok),
                    "message": message,
                    "instruction_type": instruction_type,
                    "answer_position": answer_position,
                    "eval_path": str(self.eval_path),
                    "golden_path": str(golden),
                    "output_path": str(output),
                }
            )
        except Exception as exc:
            try:
                robust_ok, robust_message = _robust_compare_workbooks(golden, output, answer_position)
            except Exception:
                report.update({"error": repr(exc)})
            else:
                report.update(
                    {
                        "score": 1.0 if robust_ok else 0.0,
                        "success": bool(robust_ok),
                        "message": robust_message,
                        "instruction_type": instruction_type if "instruction_type" in locals() else "",
                        "answer_position": answer_position if "answer_position" in locals() else "",
                        "eval_path": str(self.eval_path),
                        "golden_path": str(golden) if "golden" in locals() else "",
                        "output_path": str(output),
                        "official_evaluator_error": repr(exc),
                        "robust_fallback_used": True,
                    }
                )
        finally:
            report["elapsed_sec"] = time.time() - started
        return report


def _robust_compare_workbooks(golden_path: Path, output_path: Path, answer_position: str) -> tuple[bool, str]:
    """Fallback for public SpreadsheetBench answer-position parser edge cases.

    The official evaluator can raise on public ranges such as ``A:G`` because
    its parser expects row numbers. This fallback is still offline-only and
    still compares against the golden workbook after finalization; it simply
    interprets malformed public answer ranges more defensively.
    """

    wb_gt = openpyxl.load_workbook(filename=golden_path, data_only=True)
    wb_proc = openpyxl.load_workbook(filename=output_path, data_only=True)
    for sheet_name, cell_range in _robust_answer_ranges(answer_position, wb_gt.sheetnames):
        if sheet_name not in wb_proc.sheetnames:
            return False, f"worksheet not found: {sheet_name}"
        ws_gt = wb_gt[sheet_name]
        ws_proc = wb_proc[sheet_name]
        for row, col in _iter_robust_range_cells(cell_range, ws_gt, ws_proc):
            if not _values_equal(ws_gt.cell(row=row, column=col).value, ws_proc.cell(row=row, column=col).value):
                coord = ws_gt.cell(row=row, column=col).coordinate
                return (
                    False,
                    f"Value difference at cell {coord}: ws_gt has {ws_gt.cell(row=row, column=col).value}, "
                    f"ws_proc has {ws_proc.cell(row=row, column=col).value}",
                )
    return True, "robust fallback cell values are identical"


def _robust_answer_ranges(answer_position: str, sheet_names: list[str]) -> list[tuple[str, str]]:
    ranges: list[tuple[str, str]] = []
    default_sheet = sheet_names[0] if sheet_names else ""
    ranges.extend(_ranges_by_known_sheet_names(str(answer_position or ""), sheet_names))
    if ranges:
        return ranges
    for raw_part in _split_answer_position(str(answer_position or "")):
        part = raw_part.strip()
        if not part:
            continue
        if "!" in part:
            sheet, cell_range = part.split("!", 1)
            sheet = sheet.strip().strip("'").strip()
            cell_range = cell_range.strip().strip("'").strip()
        else:
            sheet, cell_range = default_sheet, part.strip().strip("'").strip()
        if not sheet and default_sheet:
            sheet = default_sheet
        ranges.append((sheet, cell_range))
    return ranges


def _ranges_by_known_sheet_names(answer_position: str, sheet_names: list[str]) -> list[tuple[str, str]]:
    import re

    found: list[tuple[int, str, str]] = []
    for sheet in sorted(sheet_names, key=len, reverse=True):
        pattern = re.compile(
            r"'?"
            + re.escape(sheet)
            + r"'?\s*!\s*'?(?P<range>[A-Z]{1,3}(?:\d+)?(?::[A-Z]{1,3}(?:\d+)?)?)'?",
            flags=re.IGNORECASE,
        )
        for match in pattern.finditer(answer_position):
            found.append((match.start(), sheet, match.group("range").replace("$", "")))
    found.sort(key=lambda item: item[0])
    result: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for _, sheet, cell_range in found:
        item = (sheet, cell_range)
        if item in seen:
            continue
        seen.add(item)
        result.append(item)
    return result


def _split_answer_position(answer_position: str) -> list[str]:
    parts: list[str] = []
    buf: list[str] = []
    in_quote = False
    for char in answer_position:
        if char == "'":
            in_quote = not in_quote
            buf.append(char)
            continue
        if char == "," and not in_quote:
            part = "".join(buf).strip()
            if part:
                parts.append(part)
            buf = []
            continue
        buf.append(char)
    part = "".join(buf).strip()
    if part:
        parts.append(part)
    return parts


def _iter_robust_range_cells(cell_range: str, ws_gt: Any, ws_proc: Any) -> list[tuple[int, int]]:
    from openpyxl.utils.cell import column_index_from_string, range_boundaries

    text = str(cell_range or "").replace("$", "").strip()
    column_only = __import__("re").match(r"^(?P<left>[A-Z]{1,3}):(?P<right>[A-Z]{1,3})$", text)
    if column_only:
        min_col = column_index_from_string(column_only.group("left"))
        max_col = column_index_from_string(column_only.group("right"))
        min_row = 1
        max_row = max(ws_gt.max_row, ws_proc.max_row)
    else:
        min_col, min_row, max_col, max_row = range_boundaries(text)
    return [(row, col) for col in range(min_col, max_col + 1) for row in range(min_row, max_row + 1)]


def _values_equal(left: Any, right: Any) -> bool:
    compare = _load_compare_workbooks()
    transform = compare.__globals__.get("transform_value")
    if callable(transform):
        left = transform(left)
        right = transform(right)
    if (left == "" and right is None) or (left is None and right == ""):
        return True
    if (left == "" and right == "") or (left is None and right is None):
        return True
    if type(left) != type(right):
        return False
    return left == right
