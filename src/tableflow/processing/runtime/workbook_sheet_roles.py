"""Workbook sheet labels, explicit sheet references, and formula shapes."""


from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from openpyxl.formula import Tokenizer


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
