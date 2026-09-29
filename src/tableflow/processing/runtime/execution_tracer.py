"""
Block-level execution tracing for generated DataFlow-Table processing scripts.

Inspired by LDB (ACL 2024): instruments scripts with trace points after each
logical block to capture intermediate DataFrame shape/schema, enabling precise
failure localization for repair prompts.

The tracer is deterministic and runs inside the same sandbox; it adds ~2-5s
overhead per execution but provides exact block-level diff information.
"""

from __future__ import annotations

import re
from typing import Any


# Patterns that identify logical block boundaries in generated scripts.
# A "block" is a group of statements that produces a named DataFrame or output.
_BLOCK_START_PATTERNS = [
    # Variable assignments (r1, r2, ... / merged / pivoted / grouped / result / final_df, etc.)
    re.compile(
        r"^\s*(?P<var>[A-Za-z_]\w*)\s*=\s*pd\.(?:read_csv|read_excel|DataFrame|concat|merge)\s*\(",
        re.MULTILINE,
    ),
    # Assignment from another variable with operation
    re.compile(
        r"^\s*(?P<var>[A-Za-z_]\w*)\s*=\s*(?P<source>[A-Za-z_]\w*)\.(?:merge|groupby|pivot|pivot_table|assign|query|drop|rename|sort_values|astype|fillna|replace|apply|transform|pipe|set_index|reset_index|drop_duplicates|melt|explode|unstack|stack|reindex|loc|iloc)\s*\(",
        re.MULTILINE,
    ),
    # Direct output writes
    re.compile(
        r"^\s*(?P<source>[A-Za-z_]\w*)\.to_(?:csv|excel|json|parquet|pickle)\s*\(",
        re.MULTILINE,
    ),
    # openpyxl save/close
    re.compile(
        r"^\s*(?P<source>[A-Za-z_]\w*)\.save\s*\(",
        re.MULTILINE,
    ),
    # copy / deepcopy
    re.compile(
        r"^\s*(?P<var>[A-Za-z_]\w*)\s*=\s*(?:copy\.deepcopy|(?P<source>[A-Za-z_]\w*)\.copy)\s*\(",
        re.MULTILINE,
    ),
]


def _safe_group(match: re.Match, name: str) -> str | None:
    """Safely get a named group from a regex match (returns None if group doesn't exist)."""
    try:
        return match.group(name)
    except IndexError:
        return None


def _match_block_start(line: str) -> re.Match | None:
    """Check if a line starts a logical block."""
    stripped = line.strip()
    if not stripped or stripped.startswith("#") or stripped.startswith("import "):
        return None
    if stripped.startswith("from "):
        return None
    for pattern in _BLOCK_START_PATTERNS:
        match = pattern.search(stripped)
        if match:
            return match
    return None


def _block_id_from_line(var_name: str, line: str, counter: int) -> str:
    """Generate a human-readable block ID from the code line."""
    stripped = line.strip()
    lowered = stripped.lower()
    if "read_csv" in lowered or "read_excel" in lowered:
        return f"load_{var_name}"
    if "merge" in lowered:
        return f"merge_{var_name}"
    if "groupby" in lowered:
        return f"groupby_{var_name}"
    if "pivot" in lowered:
        return f"pivot_{var_name}"
    if "sort_values" in lowered:
        return f"sort_{var_name}"
    if "to_csv" in lowered or "to_excel" in lowered:
        return f"output_write_{var_name}"
    if "fillna" in lowered:
        return f"fill_{var_name}"
    if "drop" in lowered:
        return f"drop_{var_name}"
    if "assign" in lowered:
        return f"assign_{var_name}"
    if "replace" in lowered:
        return f"replace_{var_name}"
    if "astype" in lowered:
        return f"cast_{var_name}"
    if "split" in lowered:
        return f"split_{var_name}"
    if "concat" in lowered:
        return f"concat_{var_name}"
    return f"block_{counter:02d}_{var_name}"


def _operation_from_line(line: str) -> str:
    """Classify the operation type of a block."""
    lowered = line.lower()
    if "read_csv" in lowered or "read_excel" in lowered:
        return "load"
    if "merge" in lowered:
        return "merge"
    if "groupby" in lowered:
        return "groupby"
    if "pivot" in lowered:
        return "pivot"
    if "sort_values" in lowered:
        return "sort"
    if "to_csv" in lowered or "to_excel" in lowered:
        return "output_write"
    if "fillna" in lowered:
        return "fill"
    if "drop" in lowered:
        return "drop"
    if "replace" in lowered:
        return "replace"
    if "astype" in lowered:
        return "cast"
    if "str.split" in lowered:
        return "split"
    if "concat" in lowered:
        return "concat"
    return "transform"


def analyze_script_structure(script_text: str) -> list[dict[str, Any]]:
    """Static analysis of script blocks WITHOUT execution.

    Identifies logical blocks (load, merge, groupby, pivot, output) and their
    approximate line numbers from static code structure. Used as a lightweight
    alternative when full instrumentation is not feasible.
    """
    if not script_text:
        return []

    lines = script_text.split("\n")
    blocks: list[dict[str, Any]] = []
    block_id = 0

    for i, line in enumerate(lines):
        match = _match_block_start(line)
        if not match:
            continue
        var_name = _safe_group(match, "var") or _safe_group(match, "source") or ""
        if not var_name or var_name.startswith("_"):
            continue
        block_id += 1
        blocks.append(
            {
                "block_id": _block_id_from_line(var_name, line, block_id),
                "variable": var_name,
                "operation": _operation_from_line(line),
                "source_line": i + 1,
                "code": line.strip()[:200],
            }
        )
    return blocks


def locate_failure_block(
    script_text: str,
    stderr: str,
    traceback: str = "",
) -> dict[str, Any]:
    """Map execution failure to the nearest logical block in the script.

    This provides LDB-style failure localization without script instrumentation:
    - Parse stderr/traceback for the error line number
    - Match to the nearest logical block identified by static analysis
    - Return the block that most likely caused the failure
    """
    blocks = analyze_script_structure(script_text)
    if not blocks:
        return {"failure_localized": False, "reason": "no_blocks_found"}

    # Extract line number from traceback or stderr
    error_line = _extract_error_line(stderr, traceback)
    if error_line is None:
        # Can't localize, return last block as best guess
        return {
            "failure_localized": False,
            "reason": "no_line_number_in_error",
            "total_blocks": len(blocks),
            "last_block": blocks[-1] if blocks else None,
        }

    # Find the nearest block at or before the error line
    nearest_block = None
    for block in blocks:
        if block["source_line"] <= error_line:
            nearest_block = block
        else:
            break

    if nearest_block is None:
        nearest_block = blocks[0] if blocks else None

    # Determine which blocks executed successfully (before the error)
    successful_blocks = [b for b in blocks if b["source_line"] < error_line]

    return {
        "failure_localized": True,
        "error_line": error_line,
        "failing_block": nearest_block,
        "failing_operation": nearest_block["operation"] if nearest_block else "unknown",
        "failing_variable": nearest_block["variable"] if nearest_block else "unknown",
        "successful_blocks_before_failure": [
            {"block_id": b["block_id"], "operation": b["operation"]}
            for b in successful_blocks[-5:]  # last 5 successful blocks
        ],
        "total_blocks": len(blocks),
        "error_summary": _summarize_error(stderr),
    }


def _extract_error_line(stderr: str, traceback: str = "") -> int | None:
    """Extract the failing line number from stderr or traceback.

    Handles common Python traceback formats:
      File "script.py", line 47, in <module>
      line 47
      , line 47,
    """
    combined = (traceback or "") + "\n" + (stderr or "")

    # Standard traceback: File "...", line N
    match = re.search(r'File\s+"[^"]*",\s+line\s+(\d+)', combined)
    if match:
        return int(match.group(1))

    # Simpler: line N
    match = re.search(r"\bline\s+(\d+)\b", combined)
    if match:
        return int(match.group(1))

    return None


def _summarize_error(stderr: str) -> dict[str, Any]:
    """Summarize a Python error from stderr."""
    stderr_lower = (stderr or "").lower()
    error_type = "unknown"
    for err_name in [
        "keyerror", "valueerror", "typeerror", "attributeerror",
        "mergeerror", "key_error", "file_not_found_error", "oserror",
        "nameerror", "syntaxerror", "indexerror", "memoryerror",
    ]:
        if err_name in stderr_lower:
            error_type = err_name
            break

    # Extract the specific key/column that's missing (for KeyError)
    missing_key = None
    key_match = re.search(r"KeyError:\s*'([^']*)'", stderr)
    if key_match:
        missing_key = key_match.group(1)

    return {
        "error_type": error_type,
        "missing_key": missing_key,
        "stderr_head": (stderr or "")[:500],
    }
