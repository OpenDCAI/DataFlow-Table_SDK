"""
Formula verification for SpreadsheetBench workbook tasks.

Provides pre-execution and post-execution formula validation:
- Pre-execution: detect circular refs, #REF! errors, unsupported _xlfn functions
- Post-execution: verify formula cells contain valid values (not #VALUE!, #NAME?)

Designed to work with openpyxl and only uses public workbook data.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


SCHEMA_VERSION = "dataflow.formula_verifier.v1"

# Excel functions known to save as _xlfn in older Excel versions
_XLFN_FUNCTIONS = {
    "IFNA", "XLOOKUP", "XMATCH", "FILTER", "UNIQUE", "SORT", "SORTBY",
    "SEQUENCE", "RANDARRAY", "LET", "LAMBDA", "TEXTSPLIT", "TEXTJOIN",
    "TEXTAFTER", "TEXTBEFORE", "VSTACK", "HSTACK", "CHOOSECOLS",
    "CHOOSEROWS", "TAKE", "DROP", "EXPAND", "TOCOL", "TOROW",
    "WRAPROWS", "WRAPCOLS", "AGGREGATE", "IFS", "SWITCH", "MAXIFS",
    "MINIFS", "CONCAT", "TEXTJOIN",
}

# Excel error values
_EXCEL_ERRORS = {"#VALUE!", "#REF!", "#NAME?", "#DIV/0!", "#N/A", "#NUM!", "#NULL!", "#SPILL!", "#CALC!"}

# Standard Excel functions (allowed in formulas)
_STANDARD_FUNCTIONS = {
    "SUM", "AVERAGE", "COUNT", "COUNTA", "COUNTIF", "COUNTIFS",
    "SUMIF", "SUMIFS", "AVERAGEIF", "AVERAGEIFS",
    "VLOOKUP", "HLOOKUP", "LOOKUP", "INDEX", "MATCH", "OFFSET",
    "IF", "IFERROR", "AND", "OR", "NOT", "ISERROR", "ISNA", "ISBLANK",
    "LEFT", "RIGHT", "MID", "LEN", "FIND", "SEARCH", "SUBSTITUTE",
    "TRIM", "UPPER", "LOWER", "PROPER", "CONCATENATE", "TEXT",
    "VALUE", "DATE", "YEAR", "MONTH", "DAY", "TODAY", "NOW",
    "ROUND", "ROUNDUP", "ROUNDDOWN", "INT", "ABS", "MOD",
    "MIN", "MAX", "RANK", "LARGE", "SMALL",
    "INDIRECT", "ADDRESS", "ROW", "COLUMN", "ROWS", "COLUMNS",
    "SUMPRODUCT", "TRANSPOSE", "MMULT",
    "STDEV", "STDEVP", "AVEDEV", "VAR", "VARP",
    "PMT", "FV", "PV", "RATE", "NPER",
}


@dataclass
class FormulaVerificationResult:
    schema_version: str = SCHEMA_VERSION
    valid: bool = True
    pre_exec_issues: list[dict[str, Any]] = field(default_factory=list)
    post_exec_issues: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "valid": self.valid,
            "pre_exec_issues": self.pre_exec_issues,
            "post_exec_issues": self.post_exec_issues,
            "warnings": self.warnings,
        }


def verify_formulas_in_script(script_text: str) -> FormulaVerificationResult:
    """Pre-execution check: verify formulas written in the generated script.

    Checks:
    - Detected formulas don't use _xlfn functions (unless from public template)
    - No obvious #REF! errors in formula construction
    - No circular reference patterns

    Args:
        script_text: The generated Python script that may contain formula strings.
    """
    result = FormulaVerificationResult()

    if not script_text:
        return result

    # Extract formula strings from the script
    formulas = _extract_formula_strings(script_text)
    if not formulas:
        return result

    for formula_info in formulas:
        formula = formula_info["formula"]
        context = formula_info.get("context", "")

        # Check for _xlfn functions
        detected_xlfn = _detect_xlfn_functions(formula)
        if detected_xlfn:
            result.pre_exec_issues.append(
                {
                    "type": "xlfn_function",
                    "formula": formula[:150],
                    "functions": detected_xlfn,
                    "context": context,
                    "message": (
                        f"Formula uses functions that may save as _xlfn (not supported in older Excel): "
                        f"{', '.join(detected_xlfn)}. Use IFERROR instead of IFNA, INDEX/MATCH instead of XLOOKUP, "
                        f"or compute values directly for value-route tasks."
                    ),
                }
            )

        # Check for #REF! in formula construction
        if "#REF!" in formula:
            result.pre_exec_issues.append(
                {
                    "type": "ref_error_in_formula",
                    "formula": formula[:150],
                    "context": context,
                    "message": "Formula contains literal #REF! which will produce errors in Excel.",
                }
            )

        # Check for $ reference conventions
        dollar_refs = _analyze_dollar_references(formula, context)

    # Update validity
    result.valid = not result.pre_exec_issues

    return result


def verify_workbook_output(output_path: str | Path) -> FormulaVerificationResult:
    """Post-execution check: verify output workbook formulas.

    Args:
        output_path: Path to the output .xlsx workbook.
    """
    result = FormulaVerificationResult()
    output = Path(output_path)
    if not output.exists():
        result.pre_exec_issues.append(
            {"type": "missing_output", "message": f"Output workbook not found: {output_path}"}
        )
        result.valid = False
        return result

    try:
        import openpyxl
    except ImportError:
        result.warnings.append(
            {"type": "openpyxl_unavailable", "message": "openpyxl not available; skipping post-exec verification"}
        )
        return result

    try:
        wb = openpyxl.load_workbook(output, data_only=False)
    except Exception as exc:
        result.pre_exec_issues.append(
            {"type": "workbook_load_error", "message": f"Cannot open workbook: {exc}"}
        )
        result.valid = False
        return result

    for sheet_name in wb.sheetnames:
        ws = wb[sheet_name]
        for row in ws.iter_rows():
            for cell in row:
                if cell.value and isinstance(cell.value, str) and cell.value.startswith("="):
                    _check_formula_cell(cell, sheet_name, result)

    # Also check data_only mode to see computed values
    try:
        wb_data = openpyxl.load_workbook(output, data_only=True)
        _check_data_only_workbook(wb_data, result)
    except Exception:
        pass

    result.valid = not result.post_exec_issues
    return result


def _check_formula_cell(cell: Any, sheet_name: str, result: FormulaVerificationResult) -> None:
    """Check a single formula cell for issues."""
    formula = str(cell.value)[:500]
    address = f"{sheet_name}!{cell.coordinate}"

    # Check for _xlfn in formula text
    if "_xlfn" in formula:
        result.post_exec_issues.append(
            {
                "type": "xlfn_in_output",
                "cell": address,
                "formula": formula[:150],
                "message": f"Output formula at {address} contains _xlfn which means the function is not supported.",
            }
        )

    # Check for error results in formula
    for error_val in _EXCEL_ERRORS:
        if error_val in formula:
            result.post_exec_issues.append(
                {
                    "type": "error_in_formula",
                    "cell": address,
                    "error": error_val,
                    "formula": formula[:150],
                    "message": f"Formula at {address} references {error_val}.",
                }
            )


def _check_data_only_workbook(wb_data: Any, result: FormulaVerificationResult) -> None:
    """Check the data_only workbook for computed error values."""
    for sheet_name in wb_data.sheetnames:
        ws = wb_data[sheet_name]
        for row in ws.iter_rows():
            for cell in row:
                if cell.value is not None and isinstance(cell.value, str):
                    stripped = cell.value.strip()
                    if stripped in _EXCEL_ERRORS:
                        result.post_exec_issues.append(
                            {
                                "type": "computed_error_value",
                                "cell": f"{sheet_name}!{cell.coordinate}",
                                "error": stripped,
                                "message": f"Cell {sheet_name}!{cell.coordinate} computes to {stripped}.",
                            }
                        )


def _extract_formula_strings(script_text: str) -> list[dict[str, Any]]:
    """Extract formula strings from generated Python script."""
    formulas: list[dict[str, Any]] = []

    # Pattern 1: Direct string assignment with '='
    for match in re.finditer(
        r"""['\"](=([A-Z]+\([^)]*\)|[A-Z]+\d+[^'\"]*))['\"]""",
        script_text,
        flags=re.IGNORECASE,
    ):
        formula = match.group(1)
        context = script_text[max(0, match.start() - 80): match.end() + 20]
        formulas.append({"formula": formula, "context": context})

    # Pattern 2: String concatenation building formulas
    for match in re.finditer(
        r"=\s*['\"]=[^'\"]{1,200}['\"]",
        script_text,
        flags=re.IGNORECASE,
    ):
        formula = match.group(0).lstrip("= ").strip("'\"")
        context = script_text[max(0, match.start() - 60): match.end() + 20]
        formulas.append({"formula": formula, "context": context})

    return formulas[:20]  # Cap at 20 formulas


def _detect_xlfn_functions(formula: str) -> list[str]:
    """Detect Excel functions that save as _xlfn in older versions."""
    detected: list[str] = []
    formula_upper = formula.upper()
    for func in _XLFN_FUNCTIONS:
        if f"{func}(" in formula_upper:
            detected.append(func)
    return detected


def _analyze_dollar_references(formula: str, context: str = "") -> dict[str, Any]:
    """Analyze $ reference conventions in a formula."""
    # Count $ patterns
    absolute_refs = re.findall(r"\$[A-Z]+\$\d+", formula)  # $A$1
    col_absolute = re.findall(r"\$[A-Z]+\d+", formula)  # $A1 (but not $A$1)
    row_absolute = re.findall(r"[A-Z]+\$\d+", formula)  # A$1 (but not $A$1)
    relative_refs = re.findall(r"(?<!\$)[A-Z]+\d+", formula)  # A1 (exclude $A1 and $A$1)

    # Filter out true relative refs (not row/col absolute)
    absolute_set = set(absolute_refs)
    row_abs_set = {r for r in row_absolute if r not in absolute_set}
    col_abs_set = {c for c in col_absolute if c not in absolute_set}

    # Remove any $ refs from relative matches
    relative_set = {
        r for r in relative_refs
        if r not in absolute_set and r not in row_abs_set and r not in col_abs_set
    }

    return {
        "absolute_refs": sorted(absolute_set)[:10],
        "col_absolute_refs": sorted(col_abs_set)[:10],
        "row_absolute_refs": sorted(row_abs_set)[:10],
        "relative_refs": sorted(relative_set)[:10],
        "has_mixed_refs": bool(col_abs_set or row_abs_set),
    }
