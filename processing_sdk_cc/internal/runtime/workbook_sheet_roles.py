"""Fail-closed workbook sheet-role isolation for runtime inputs.

The runtime may inspect a workbook through MCP tools or execute generated Python
against its staged copy.  Role-sensitive sheets therefore have to be sanitized
in the staged file itself; prompt-only warnings are not a security boundary.
"""

from __future__ import annotations

import re
import unicodedata
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from openpyxl import load_workbook
from openpyxl.cell.cell import MergedCell
from openpyxl.formula import Tokenizer
from openpyxl.formatting.formatting import ConditionalFormattingList
from openpyxl.worksheet.datavalidation import DataValidationList


_WORKBOOK_SUFFIXES = {".xlsx", ".xlsm", ".xltx", ".xltm"}
_UNSUPPORTED_LEGACY_WORKBOOK_SUFFIXES = {".xls", ".xlsb", ".xlt"}
_ANSWER_LIKE_NAMES = {
    "answer",
    "answers",
    "answer key",
    "answer sheet",
    "correct answer",
    "correct output",
    "correct result",
    "desired output",
    "desired result",
    "expected",
    "expected answer",
    "expected answers",
    "expected output",
    "expected result",
    "expected results",
    "expected value",
    "expected values",
    "final answer",
    "gold",
    "gold answer",
    "gold standard",
    "golden",
    "golden answer",
    "ground truth",
    "ground truth output",
    "ground truth result",
    "ground truth values",
    "reference answer",
    "sample answer",
    "solution",
    "solutions",
    "solution key",
    "solution output",
    "solution result",
    "solution sheet",
    "target answer",
    "truth",
}
_TEMPLATE_LIKE_NAMES = {
    "demo",
    "demonstration",
    "example",
    "example output",
    "example template",
    "examples",
    "exemplar",
    "expected format",
    "reference",
    "reference output",
    "reference template",
    "sample",
    "sample output",
    "sample template",
    "samples",
    "template",
    "templates",
}
_GENERIC_TEMPLATE_NAMES = {"example", "examples", "reference", "sample", "samples"}
_COPY_SUFFIX_RE = re.compile(
    r"(?:\s+(?:copy|sheet|tab|worksheet))?(?:\s+\d+)$",
    flags=re.IGNORECASE,
)
_SAFE_FORMULA_FUNCTIONS = {
    "ABS",
    "AND",
    "AVERAGE",
    "COLUMN",
    "CONCAT",
    "CONCATENATE",
    "COUNT",
    "COUNTA",
    "COUNTIF",
    "COUNTIFS",
    "DATE",
    "DAY",
    "HLOOKUP",
    "IF",
    "IFERROR",
    "INDEX",
    "ISBLANK",
    "ISNA",
    "LEFT",
    "LEN",
    "LOOKUP",
    "MATCH",
    "MAX",
    "MID",
    "MIN",
    "MOD",
    "MONTH",
    "NOT",
    "OR",
    "RIGHT",
    "ROUND",
    "ROW",
    "SUM",
    "SUMIF",
    "SUMIFS",
    "TEXT",
    "TIME",
    "TRIM",
    "VLOOKUP",
    "YEAR",
}


@dataclass(frozen=True)
class SheetRole:
    role: str
    normalized_name: str
    values_accessible: bool
    basis: str = "normalized_sheet_name"

    @property
    def is_isolated(self) -> bool:
        return not self.values_accessible


def normalize_sheet_role_name(name: str) -> str:
    text = unicodedata.normalize("NFKC", str(name or "")).casefold()
    text = text.replace("_", " ")
    text = re.sub(r"[^\w]+", " ", text, flags=re.UNICODE)
    text = re.sub(r"\s+", " ", text).strip()
    previous = ""
    while text and text != previous:
        previous = text
        text = _COPY_SUFFIX_RE.sub("", text).strip()
    return text


def classify_sheet_role(name: str) -> SheetRole:
    normalized = normalize_sheet_role_name(name)
    if normalized in _ANSWER_LIKE_NAMES:
        return SheetRole("answer_like", normalized, False, "strong_answer_like_name")
    if normalized in _TEMPLATE_LIKE_NAMES:
        basis = "generic_template_like_name" if normalized in _GENERIC_TEMPLATE_NAMES else "strong_template_like_name"
        return SheetRole("template_like", normalized, False, basis)
    return SheetRole("source", normalized, True, "no_sensitive_role_signal")


def task_explicitly_mentions_sheet(task_objective: str, sheet_name: str) -> bool:
    """Recognize public sheet references without treating generic prose as one."""

    task = str(task_objective or "")
    if not task or not sheet_name:
        return False
    escaped = re.escape(sheet_name)
    patterns = (
        rf"(?:'|\")\s*{escaped}\s*(?:'|\")\s*!?",
        rf"(?<![\w]){escaped}\s*!\s*\$?[A-Z]{{1,3}}\$?\d+",
        rf"\b(?:input|source|target|output|destination)\s+(?:work)?sheet\s*[:=]?\s*(?:'|\")?{escaped}(?:'|\")?\b",
        rf"\b(?:work)?sheet\s+(?:named|called)\s+(?:'|\")?{escaped}(?:'|\")?\b",
    )
    return any(re.search(pattern, task, flags=re.IGNORECASE) for pattern in patterns)


def task_designates_sheet_as_source(task_objective: str, sheet_name: str) -> bool:
    """Require explicit source semantics before overriding a generic role name."""

    task = str(task_objective or "")
    if not task or not sheet_name:
        return False
    escaped = re.escape(sheet_name)
    quoted = rf"(?:'|\")?\s*{escaped}\s*(?:'|\")?"
    source_role = r"(?:source|input|lookup|mapping|reference|data)"
    patterns = (
        rf"\b{source_role}\s+(?:work)?sheet\s*(?:named|called|[:=])?\s*{quoted}",
        rf"\b{source_role}\s+(?:table|tab)\s*(?:named|called|[:=])?\s*{quoted}",
        rf"\b(?:read|load|use|look\s*up|lookup|match)\b[^.;\n]{{0,80}}\b(?:from|in|against)\s+{quoted}\s+(?:work)?sheet\b",
        rf"\b(?:read|load|use)\s+(?:the\s+)?(?:'|\")?{escaped}(?:'|\")?\s+(?:work)?sheet\s+as\s+(?:an?\s+)?{source_role}\b",
        rf"{quoted}\s+(?:work)?sheet\s+(?:is|serves\s+as)\s+(?:the\s+|an?\s+)?{source_role}\b",
    )
    return any(re.search(pattern, task, flags=re.IGNORECASE) for pattern in patterns)


def resolve_sheet_role(name: str, *, task_objective: str = "") -> SheetRole:
    role = classify_sheet_role(name)
    if (
        role.normalized_name in _GENERIC_TEMPLATE_NAMES
        and task_designates_sheet_as_source(task_objective, name)
    ):
        return SheetRole(
            "source",
            role.normalized_name,
            True,
            "public_task_explicitly_designates_generic_name_as_source",
        )
    return role


def formula_shape(formula: str) -> str:
    """Return formula topology without cell references or literal operands."""

    try:
        tokens = Tokenizer(str(formula or "")).items
    except Exception:
        return "FORMULA"
    parts: list[str] = []
    for token in tokens:
        token_type = str(token.type or "")
        subtype = str(token.subtype or "")
        value = str(token.value or "")
        if token_type == "WSPACE":
            continue
        if token_type == "OPERAND":
            parts.append(
                {
                    "RANGE": "REF",
                    "TEXT": "TEXT",
                    "NUMBER": "NUMBER",
                    "LOGICAL": "BOOLEAN",
                    "ERROR": "ERROR",
                }.get(subtype, "OPERAND")
            )
            continue
        if token_type == "FUNC":
            if subtype == "OPEN":
                function_name = re.sub(r"[^A-Za-z0-9_.]", "", value.rstrip("("))
                normalized_function = function_name.upper()
                if normalized_function not in _SAFE_FORMULA_FUNCTIONS:
                    normalized_function = "OTHER"
                parts.append(f"FUNC:{normalized_function}(")
            else:
                parts.append(")")
            continue
        if token_type in {"OP_PRE", "OP_IN", "OP_POST"}:
            parts.append(value if value in {"+", "-", "*", "/", "^", "&", "=", "<>", "<", ">", "<=", ">=", "%"} else "OP")
            continue
        if token_type == "SEP":
            parts.append("ARG" if subtype == "ARG" else "ROW")
            continue
        if token_type == "PAREN":
            parts.append(value if value in {"(", ")"} else "PAREN")
            continue
        parts.append(token_type or "TOKEN")
    return " ".join(parts)[:240] or "FORMULA"


def _chart_references_sheet(chart: Any, isolated_names: set[str]) -> bool:
    reference_paths = (
        ("val", "numRef", "f"),
        ("val", "strRef", "f"),
        ("xVal", "numRef", "f"),
        ("yVal", "numRef", "f"),
        ("cat", "numRef", "f"),
        ("cat", "strRef", "f"),
        ("tx", "strRef", "f"),
    )
    for series in getattr(chart, "ser", []) or []:
        for path in reference_paths:
            value: Any = series
            for attribute in path:
                value = getattr(value, attribute, None)
                if value is None:
                    break
            formula = str(value or "").casefold()
            if any(name.casefold() in formula for name in isolated_names):
                return True
    return False


def _remove_isolated_defined_names(workbook: Any, isolated_names: set[str]) -> int:
    removed_count = 0
    for name, definition in list(workbook.defined_names.items()):
        definition_text = str(getattr(definition, "attr_text", "") or "").casefold()
        if any(
            re.search(rf"(?:^|[!'\"])\s*{re.escape(sheet.casefold())}\s*(?:'|!)", definition_text)
            for sheet in isolated_names
        ):
            removed_count += 1
            del workbook.defined_names[name]
    return removed_count


def isolate_workbook_sheet_values(
    path: str | Path,
    *,
    task_objective: str = "",
) -> dict[str, Any]:
    """Sanitize role-sensitive sheets in an already staged workbook copy."""

    workbook_path = Path(path)
    if workbook_path.suffix.lower() in _UNSUPPORTED_LEGACY_WORKBOOK_SUFFIXES:
        raise RuntimeError(
            f"sheet_role_isolation_failed_closed:{workbook_path.name}:unsupported_legacy_workbook"
        )
    if workbook_path.suffix.lower() not in _WORKBOOK_SUFFIXES:
        return {
            "schema_version": "dataflow.runtime_sheet_role_policy.v1",
            "applied": False,
            "reason": "not_ooxml_workbook",
            "sheets": [],
        }
    preserve_vba = False
    if workbook_path.suffix.lower() in {".xlsm", ".xltm"}:
        try:
            with zipfile.ZipFile(workbook_path) as archive:
                preserve_vba = "xl/vbaProject.bin" in archive.namelist()
        except (OSError, zipfile.BadZipFile):
            preserve_vba = False
    try:
        workbook = load_workbook(
            workbook_path,
            data_only=False,
            read_only=False,
            keep_vba=preserve_vba,
            keep_links=False,
        )
    except Exception as exc:
        raise RuntimeError(
            f"sheet_role_isolation_failed_closed:{workbook_path.name}:{type(exc).__name__}"
        ) from exc

    sheet_roles = {
        worksheet.title: resolve_sheet_role(
            worksheet.title,
            task_objective=task_objective,
        )
        for worksheet in workbook.worksheets
    }
    isolated_names = {name for name, role in sheet_roles.items() if role.is_isolated}
    reports: list[dict[str, Any]] = []
    for worksheet in workbook.worksheets:
        role = sheet_roles[worksheet.title]
        explicitly_mentioned = task_explicitly_mentions_sheet(task_objective, worksheet.title)
        if not role.is_isolated:
            reports.append(
                {
                    "sheet": worksheet.title,
                    "role": role.role,
                    "normalized_name": role.normalized_name,
                    "role_basis": role.basis,
                    "values_accessible": True,
                    "task_explicitly_mentions_sheet": explicitly_mentioned,
                    "action": "unchanged",
                }
            )
            continue

        masked_values = 0
        masked_formulas = 0
        removed_comments = 0
        removed_hyperlinks = 0
        formula_shapes: list[dict[str, str]] = []
        for cell in list(getattr(worksheet, "_cells", {}).values()):
            if isinstance(cell, MergedCell):
                continue
            value = cell.value
            is_formula = cell.data_type == "f" or (isinstance(value, str) and value.startswith("="))
            if is_formula:
                masked_formulas += 1
                if len(formula_shapes) < 64:
                    formula_shapes.append({"cell": cell.coordinate, "shape": formula_shape(str(value))})
                cell.value = "=NA()" if role.role == "template_like" else None
            elif value is not None:
                masked_values += 1
                cell.value = None
            if cell.comment is not None:
                removed_comments += 1
                cell.comment = None
            if cell.hyperlink is not None:
                removed_hyperlinks += 1
                cell.hyperlink = None

        removed_table_count = len(getattr(worksheet, "tables", {}))
        getattr(worksheet, "_tables", {}).clear()
        removed_charts = len(getattr(worksheet, "_charts", []) or [])
        removed_images = len(getattr(worksheet, "_images", []) or [])
        worksheet._charts = []
        worksheet._images = []
        worksheet.conditional_formatting = ConditionalFormattingList()
        worksheet.data_validations = DataValidationList()
        worksheet.auto_filter.ref = None
        reports.append(
            {
                "sheet": worksheet.title,
                "role": role.role,
                "normalized_name": role.normalized_name,
                "role_basis": role.basis,
                "values_accessible": False,
                "task_explicitly_mentions_sheet": explicitly_mentioned,
                "action": (
                    "explicitly_mentioned_but_values_masked"
                    if explicitly_mentioned
                    else "values_masked"
                ),
                "masked_literal_cell_count": masked_values,
                "masked_formula_cell_count": masked_formulas,
                "removed_comment_count": removed_comments,
                "removed_hyperlink_count": removed_hyperlinks,
                "removed_table_count": removed_table_count,
                "removed_chart_count": removed_charts,
                "removed_image_count": removed_images,
                "formula_shapes": formula_shapes,
                "formula_shape_truncated": masked_formulas > len(formula_shapes),
            }
        )

    removed_linked_charts = 0
    if isolated_names:
        for worksheet in workbook.worksheets:
            kept_charts = []
            for chart in getattr(worksheet, "_charts", []) or []:
                if _chart_references_sheet(chart, isolated_names):
                    removed_linked_charts += 1
                else:
                    kept_charts.append(chart)
            worksheet._charts = kept_charts
        removed_defined_name_count = _remove_isolated_defined_names(workbook, isolated_names)
        workbook.save(workbook_path)
    else:
        removed_defined_name_count = 0

    result = {
        "schema_version": "dataflow.runtime_sheet_role_policy.v1",
        "applied": bool(isolated_names),
        "policy": "fail_closed_role_values_physically_masked_in_staged_copy",
        "classification_inputs": ["public_sheet_names", "public_task_text"],
        "evaluation_artifacts_used": False,
        "macro_project_removed": False,
        "macro_project_preserved": preserve_vba,
        "isolated_sheet_count": len(isolated_names),
        "removed_defined_name_count": removed_defined_name_count,
        "removed_cross_sheet_chart_count": removed_linked_charts,
        "sheets": reports,
    }
    workbook.close()
    return result


def compact_sheet_role_report(report: dict[str, Any]) -> dict[str, Any]:
    all_sheets = list(report.get("sheets") or [])
    isolated = [item for item in all_sheets if not bool(item.get("values_accessible"))]
    ordinary = [item for item in all_sheets if bool(item.get("values_accessible"))]
    selected_sheets = (isolated[:32] + ordinary[:16])[:48]
    return {
        "schema_version": report.get("schema_version"),
        "applied": bool(report.get("applied")),
        "policy": report.get("policy") or "",
        "classification_inputs": list(report.get("classification_inputs") or []),
        "evaluation_artifacts_used": bool(report.get("evaluation_artifacts_used")),
        "macro_project_removed": bool(report.get("macro_project_removed")),
        "macro_project_preserved": bool(report.get("macro_project_preserved")),
        "isolated_sheet_count": int(report.get("isolated_sheet_count") or 0),
        "reported_sheet_count": len(selected_sheets),
        "omitted_sheet_count": max(0, len(all_sheets) - len(selected_sheets)),
        "sheets": [
            {
                "sheet": item.get("sheet"),
                "role": item.get("role"),
                "role_basis": item.get("role_basis"),
                "values_accessible": bool(item.get("values_accessible")),
                "task_explicitly_mentions_sheet": bool(item.get("task_explicitly_mentions_sheet")),
                "action": item.get("action"),
                "masked_literal_cell_count": int(item.get("masked_literal_cell_count") or 0),
                "masked_formula_cell_count": int(item.get("masked_formula_cell_count") or 0),
                "formula_shapes": list(item.get("formula_shapes") or [])[:8],
                "formula_shape_truncated": bool(item.get("formula_shape_truncated"))
                or len(item.get("formula_shapes") or []) > 8,
            }
            for item in selected_sheets
        ],
    }
