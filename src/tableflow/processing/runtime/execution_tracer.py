"""
Block-level execution tracing for generated DataFlow-Table processing scripts.

Inspired by LDB (ACL 2024): instruments scripts with trace points after each
logical block to capture intermediate DataFrame shape/schema, enabling precise
failure localization for repair prompts.

The tracer is deterministic and runs inside the same sandbox; it adds ~2-5s
overhead per execution but provides exact block-level diff information.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


SCHEMA_VERSION = "dataflow.execution_trace.v1"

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

_OUTPUT_WRITE_PATTERNS = re.compile(
    r"(?:\.to_csv|\.to_excel|\.to_json|\.to_parquet|\.save|openpyxl\.Workbook)\s*\(",
)

_TRACE_MARKER = "__DF_TRACE_MARKER__"


@dataclass
class BlockTrace:
    """Information captured at a single trace point."""

    block_id: str
    variable_name: str
    operation: str  # "read_csv", "merge", "groupby", "pivot", "output_write", "transform", etc.
    source_line: int  # approximate line number in original script
    shape: tuple[int, int] | None = None  # (rows, cols) after block execution
    columns: list[str] | None = None
    dtypes: dict[str, str] | None = None
    ok: bool = True
    error: str | None = None
    row_delta: int | None = None  # row count change vs previous block
    col_delta: int | None = None  # column count change vs previous block


@dataclass
class ExecutionTrace:
    schema_version: str = SCHEMA_VERSION
    blocks: list[BlockTrace] = field(default_factory=list)
    first_failure: BlockTrace | None = None
    total_blocks: int = 0
    ok_blocks: int = 0
    error_blocks: int = 0
    trace_raw: str = ""

    def anomaly_report(self) -> dict[str, Any]:
        """Produce an anomaly report consumable by repair prompts."""
        anomalies: list[dict[str, Any]] = []
        prev_shape: tuple[int, int] | None = None
        for block in self.blocks:
            if not block.ok:
                anomalies.append(
                    {
                        "type": "execution_error",
                        "block_id": block.block_id,
                        "variable": block.variable_name,
                        "error": block.error,
                        "source_line": block.source_line,
                    }
                )
                break
            if block.shape and prev_shape:
                row_delta = block.shape[0] - prev_shape[0]
                col_delta = block.shape[1] - prev_shape[1]
                if block.operation == "merge" and row_delta < -100:
                    anomalies.append(
                        {
                            "type": "unexpected_row_loss",
                            "block_id": block.block_id,
                            "variable": block.variable_name,
                            "rows_before": prev_shape[0],
                            "rows_after": block.shape[0],
                            "row_delta": row_delta,
                            "possible_cause": "inner join dropping unmatched rows or key mismatch",
                        }
                    )
                if block.operation == "merge" and row_delta > 500:
                    anomalies.append(
                        {
                            "type": "possible_row_explosion",
                            "block_id": block.block_id,
                            "variable": block.variable_name,
                            "rows_before": prev_shape[0],
                            "rows_after": block.shape[0],
                            "row_delta": row_delta,
                            "possible_cause": "many-to-many join or duplicate keys",
                        }
                    )
                if block.operation == "groupby" and row_delta >= 0 and block.shape[0] >= prev_shape[0]:
                    # groupby should reduce rows; if it doesn't, something is wrong
                    anomalies.append(
                        {
                            "type": "groupby_no_reduction",
                            "block_id": block.block_id,
                            "variable": block.variable_name,
                            "rows_before": prev_shape[0],
                            "rows_after": block.shape[0],
                            "possible_cause": "transform() used instead of agg(), or groupby key is unique per row",
                        }
                    )
            if block.shape:
                prev_shape = block.shape
        return {
            "anomalies": anomalies,
            "block_count": self.total_blocks,
            "failure_block": (
                {
                    "block_id": self.first_failure.block_id,
                    "variable": self.first_failure.variable_name,
                    "operation": self.first_failure.operation,
                }
                if self.first_failure
                else None
            ),
        }


def instrument_script(script_text: str) -> str:
    """Insert trace statements after each logical block in a processing script.

    The instrumented script writes trace markers to stdout that can be parsed
    by parse_trace_output(). The trace overhead is minimal (~2-5s total).

    Trace format (one JSON line per block):
        __DF_TRACE_MARKER__{"block_id": "load_input1", "variable": "df1",
                             "shape": [1000, 8], "columns": [...], "ok": true}
    """
    lines = script_text.split("\n")
    instrumented: list[str] = []
    block_counter = 0

    # Insert import at the top after existing imports
    import_inserted = False

    for i, line in enumerate(lines):
        instrumented.append(line)

        match = _match_block_start(line)
        if not match:
            # Check if this is a continuation of a multi-line block start
            continue

        var_name = _safe_group(match, "var") or _safe_group(match, "source") or ""
        if not var_name or var_name.startswith("_"):
            continue

        block_counter += 1
        block_id = _block_id_from_line(var_name, line, block_counter)
        operation = _operation_from_line(line)

        trace_json = json.dumps(
            {
                "block_id": block_id,
                "variable": var_name,
                "operation": operation,
                "source_line": i + 1,
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )
        indent = _detect_indent(line)
        instrumented.append(
            f'{indent}print("{_TRACE_MARKER}" + '
            f"json.dumps({{"
            f'"block_id": {json.dumps(block_id)}, '
            f'"variable": {json.dumps(var_name)}, '
            f'"ok": True, '
            f'"shape": list({var_name}.shape) if hasattr({var_name}, "shape") else None, '
            f'"columns": [str(c) for c in {var_name}.columns] if hasattr({var_name}, "columns") and hasattr({var_name}, "dtypes") else None, '
            f'"dtypes": {{str(k): str(v) for k, v in {var_name}.dtypes.items()}} if hasattr({var_name}, "dtypes") else None'
            f'}}, default=str))'
        )

        if not import_inserted:
            # Ensure json is imported
            instrumented.insert(0, "import json  # execution tracer")
            import_inserted = True

    return "\n".join(instrumented)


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


def _detect_indent(line: str) -> str:
    """Detect the indentation of a line."""
    match = re.match(r"^(\s*)", line)
    return match.group(1) if match else ""


def parse_trace_output(stdout: str, stderr: str = "") -> ExecutionTrace:
    """Parse trace markers from sandbox execution output.

    Each trace marker is a JSON line prefixed with __DF_TRACE_MARKER__.
    """
    trace = ExecutionTrace()
    trace.trace_raw = stdout
    blocks: list[BlockTrace] = []
    ok_count = 0
    error_count = 0
    first_failure = None
    prev_shape: tuple[int, int] | None = None

    for line in stdout.split("\n"):
        line = line.strip()
        if _TRACE_MARKER not in line:
            continue
        try:
            json_str = line.split(_TRACE_MARKER, 1)[1].strip()
            data = json.loads(json_str)
        except (json.JSONDecodeError, IndexError):
            continue

        block = BlockTrace(
            block_id=data.get("block_id", "unknown"),
            variable_name=data.get("variable", "unknown"),
            operation=_operation_from_line(data.get("block_id", "")),
            source_line=data.get("source_line", 0),
            shape=(
                tuple(data["shape"]) if isinstance(data.get("shape"), list) and len(data["shape"]) == 2 else None
            ),
            columns=(
                [str(c) for c in data["columns"]]
                if isinstance(data.get("columns"), list)
                else None
            ),
            dtypes=(
                {str(k): str(v) for k, v in data["dtypes"].items()}
                if isinstance(data.get("dtypes"), dict)
                else None
            ),
            ok=bool(data.get("ok", True)),
            error=data.get("error"),
        )

        if block.shape and prev_shape and block.shape != prev_shape:
            block.row_delta = block.shape[0] - prev_shape[0]
            block.col_delta = block.shape[1] - prev_shape[1]

        if block.ok:
            ok_count += 1
        else:
            error_count += 1
            if first_failure is None:
                first_failure = block

        if block.shape:
            prev_shape = block.shape
        blocks.append(block)

    # Check stderr for errors that happened after the last trace point
    if stderr and not first_failure:
        error_block = BlockTrace(
            block_id="post_trace_error",
            variable_name="<unknown>",
            operation="unknown",
            source_line=0,
            ok=False,
            error=stderr[:1000],
        )
        blocks.append(error_block)
        error_count += 1
    if stderr and first_failure:
        # Append stderr to existing first failure for richer context
        first_failure.error = (first_failure.error or "") + "\n--- stderr ---\n" + stderr[:1000]

    trace.blocks = blocks
    trace.total_blocks = len(blocks)
    trace.ok_blocks = ok_count
    trace.error_blocks = error_count
    trace.first_failure = first_failure
    return trace


def trace_summary_for_repair(trace: ExecutionTrace) -> str:
    """Produce a compact repair-oriented trace summary.

    Designed to fit into repair context without consuming excessive token budget.
    """
    if not trace.blocks:
        return ""

    lines: list[str] = ["## Block-level execution trace"]
    lines.append("")

    for block in trace.blocks:
        status = "✓" if block.ok else "✗"
        shape_str = f"({block.shape[0]}, {block.shape[1]})" if block.shape else "?"
        delta_str = ""
        if block.row_delta is not None and block.row_delta != 0:
            delta_str = f" [Δrows: {block.row_delta:+d}]"
        lines.append(f"  {status} {block.block_id} ({block.operation}): shape={shape_str}{delta_str}")
        if block.error:
            lines.append(f"     ERROR: {block.error[:200]}")

    if trace.first_failure:
        lines.append("")
        lines.append(
            f"First failure at: {trace.first_failure.block_id} "
            f"(variable={trace.first_failure.variable_name})"
        )
        if trace.first_failure.error:
            lines.append(f"  Error: {trace.first_failure.error[:300]}")

    return "\n".join(lines)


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


def trace_json_for_prompt(trace: ExecutionTrace) -> dict[str, Any]:
    """Produce a compact JSON trace for embedding in orchestrator prompts."""
    return {
        "schema_version": SCHEMA_VERSION,
        "block_count": trace.total_blocks,
        "error_count": trace.error_blocks,
        "blocks": [
            {
                "id": block.block_id,
                "var": block.variable_name,
                "op": block.operation,
                "shape": list(block.shape) if block.shape else None,
                "ok": block.ok,
                "error": (block.error or "")[:200] if block.error else None,
                "row_delta": block.row_delta,
                "col_delta": block.col_delta,
            }
            for block in trace.blocks
        ],
        "first_failure_block_id": trace.first_failure.block_id if trace.first_failure else None,
        "anomalies": trace.anomaly_report()["anomalies"],
    }
