from __future__ import annotations

from enum import Enum
from typing import Dict


class ErrorType(str, Enum):
    TABLE_NOT_FOUND = "table_not_found"
    COLUMN_NOT_FOUND = "column_not_found"
    SYNTAX_ERROR = "syntax_error"
    AMBIGUOUS_COLUMN = "ambiguous_column"
    TYPE_MISMATCH = "type_mismatch"
    TIMEOUT = "timeout"
    EMPTY_SQL = "empty_sql"
    UNKNOWN = "unknown"


def classify_error(error_message: str) -> Dict[str, str]:
    text = (error_message or "").lower()
    if "no such table" in text or "table" in text and "not found" in text:
        return {"error_type": ErrorType.TABLE_NOT_FOUND.value}
    if "no such column" in text or "column" in text and "not found" in text:
        return {"error_type": ErrorType.COLUMN_NOT_FOUND.value}
    if "ambiguous" in text:
        return {"error_type": ErrorType.AMBIGUOUS_COLUMN.value}
    if "type" in text and ("mismatch" in text or "cannot" in text):
        return {"error_type": ErrorType.TYPE_MISMATCH.value}
    if "syntax" in text or "parser" in text:
        return {"error_type": ErrorType.SYNTAX_ERROR.value}
    if "timeout" in text or "timed out" in text:
        return {"error_type": ErrorType.TIMEOUT.value}
    if "empty sql" in text:
        return {"error_type": ErrorType.EMPTY_SQL.value}
    return {"error_type": ErrorType.UNKNOWN.value}

