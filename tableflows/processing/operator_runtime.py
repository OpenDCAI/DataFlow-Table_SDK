from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


SUPPORTED_OUTPUT_SUFFIXES = {".csv", ".tsv", ".xlsx", ".xls", ".json", ".jsonl"}
UNSUPPORTED_FIRST_PASS_HINTS = {"filter", "excel_range_inspection"}


@dataclass(frozen=True)
class OperatorRuntimePlan:
    """A deterministic, public-contract-only executable operator plan."""

    selected: bool
    reason: str
    code: str = ""
    trace: dict[str, Any] = field(default_factory=dict)


def build_operator_runtime_script(
    *,
    raw_paths: list[str | Path],
    task_contract: dict[str, Any] | None,
    workbook_profile: dict[str, Any] | None,
    plan_ir: dict[str, Any] | None,
    operator_skills: list[dict[str, Any]] | None = None,
) -> OperatorRuntimePlan:
    """Build a safe deterministic script for simple public table operations.

    This is intentionally conservative. It declines when the public contract does
    not contain enough information, leaving the task to the SDK/code path.
    """

    contract = task_contract if isinstance(task_contract, dict) else {}
    profile = workbook_profile if isinstance(workbook_profile, dict) else {}
    plan = plan_ir if isinstance(plan_ir, dict) else {}
    raw_path_list = [Path(path) for path in raw_paths or []]
    reasons: list[str] = []
    operators: list[dict[str, Any]] = []

    if not raw_path_list:
        return _decline("no_input_files", reasons)

    operation_hints = contract.get("operation_hints", {}) if isinstance(contract, dict) else {}
    requested_hints = {
        str(name)
        for name, enabled in operation_hints.items()
        if bool(enabled)
    }
    unsupported = sorted(requested_hints & UNSUPPORTED_FIRST_PASS_HINTS)
    if unsupported:
        return _decline(f"unsupported_requested_hints:{','.join(unsupported)}", reasons)

    suffix = _output_suffix(contract, raw_path_list)
    if suffix not in SUPPORTED_OUTPUT_SUFFIXES:
        return _decline(f"unsupported_output_suffix:{suffix or '<empty>'}", reasons)

    input_suffixes = {path.suffix.lower() for path in raw_path_list}
    unsupported_inputs = sorted(
        suffix for suffix in input_suffixes if suffix not in {".csv", ".tsv", ".xlsx", ".xls", ".json", ".jsonl"}
    )
    if unsupported_inputs:
        return _decline(f"unsupported_input_suffix:{','.join(unsupported_inputs)}", reasons)

    if operation_hints.get("join"):
        join = _build_join_operator(contract=contract, profile=profile)
        if not join:
            return _decline("join_requested_but_not_resolved", reasons)
        operators.append(join)

    if operation_hints.get("deduplicate"):
        dedup = _build_dedup_operator(contract)
        if not dedup:
            return _decline("deduplicate_requested_but_key_missing", reasons)
        operators.append(dedup)

    if operation_hints.get("groupby"):
        groupby = _build_groupby_operator(contract=contract, profile=profile)
        if not groupby:
            return _decline("groupby_requested_but_not_resolved", reasons)
        operators.append(groupby)

    if operation_hints.get("sort"):
        sort = _build_sort_operator(contract)
        if not sort:
            return _decline("sort_requested_but_columns_missing", reasons)
        operators.append(sort)

    if operation_hints.get("top_k"):
        top_k = _build_top_k_operator(contract)
        if not top_k:
            return _decline("top_k_requested_but_k_missing", reasons)
        if not operation_hints.get("sort") and top_k.get("mode") == "top":
            return _decline("top_k_without_sort_contract", reasons)
        operators.append(top_k)

    projection = _build_projection_operator(contract)
    if projection:
        operators.append(projection)

    pure_format_conversion = (
        bool(operation_hints.get("format_conversion"))
        and not [hint for hint in requested_hints if hint != "format_conversion"]
    )
    if not operators and not pure_format_conversion:
        return _decline("no_operator_runtime_match", reasons)

    spec = {
        "schema_version": "p2.operator_runtime_spec.v1",
        "source": "public_contract_only_operator_runtime",
        "operators": operators,
        "output": {
            "suffix": suffix,
            "filename": _output_filename(contract, suffix),
        },
        "plan_step_ids": _plan_step_ids(plan),
        "operator_skill_names": [
            str(item.get("name"))
            for item in operator_skills or []
            if isinstance(item, dict) and item.get("name")
        ],
    }
    trace = {
        "schema_version": "p2.operator_runtime_trace.v1",
        "selected": True,
        "reason": "public_contract_operator_runtime_selected",
        "selected_operator_names": [item["name"] for item in operators] or ["format_conversion"],
        "operator_count": len(operators),
        "plan_step_ids": spec["plan_step_ids"],
        "public_contract_only": True,
        "forbidden_inputs": [
            "hidden_answer",
            "ground_truth",
            "official_benchmark_score",
            "task_id_specific_patch",
        ],
    }
    return OperatorRuntimePlan(
        selected=True,
        reason="public_contract_operator_runtime_selected",
        code=_render_operator_script(spec),
        trace=trace,
    )


def _decline(reason: str, reasons: list[str]) -> OperatorRuntimePlan:
    trace = {
        "schema_version": "p2.operator_runtime_trace.v1",
        "selected": False,
        "reason": reason,
        "details": reasons,
        "public_contract_only": True,
    }
    return OperatorRuntimePlan(selected=False, reason=reason, trace=trace)


def _output_suffix(contract: dict[str, Any], raw_paths: list[Path]) -> str:
    expected = contract.get("expected_output", {}) if isinstance(contract, dict) else {}
    suffix = str(expected.get("suffix_hint") or "").strip().lower()
    if suffix and not suffix.startswith("."):
        suffix = "." + suffix
    if suffix:
        return suffix
    return raw_paths[0].suffix.lower() if raw_paths else ".csv"


def _output_filename(contract: dict[str, Any], suffix: str) -> str:
    expected = contract.get("expected_output", {}) if isinstance(contract, dict) else {}
    hints = expected.get("filename_hints", []) if isinstance(expected, dict) else []
    for hint in hints or []:
        name = Path(str(hint)).name
        if name:
            return name
    return f"output{suffix}"


def _plan_step_ids(plan: dict[str, Any]) -> list[str]:
    return [
        str(step.get("id"))
        for step in plan.get("steps", []) or []
        if isinstance(step, dict) and step.get("id")
    ]


def _build_projection_operator(contract: dict[str, Any]) -> dict[str, Any] | None:
    schema = contract.get("schema_constraints", {}) if isinstance(contract, dict) else {}
    columns = [
        str(column)
        for column in schema.get("exact_projection_columns", []) or []
        if str(column).strip()
    ]
    if not schema.get("exact_projection_requested") or not columns:
        return None
    return {
        "name": "exact_schema_projection",
        "capability": "schema",
        "columns": columns,
    }


def _build_dedup_operator(contract: dict[str, Any]) -> dict[str, Any] | None:
    dedup = contract.get("dedup_constraints", {}) if isinstance(contract, dict) else {}
    keys = [str(key) for key in dedup.get("dedup_key_hints", []) or [] if str(key).strip()]
    if not dedup.get("dedup_requested") or not keys:
        return None
    return {
        "name": "deduplicate_by_key",
        "capability": "deduplication",
        "keys": keys,
        "keep": "first",
        "expected_rows": dedup.get("key_unique_count_hint"),
    }


def _build_join_operator(
    *,
    contract: dict[str, Any],
    profile: dict[str, Any],
) -> dict[str, Any] | None:
    join = contract.get("join_constraints", {}) if isinstance(contract, dict) else {}
    cardinality = contract.get("join_cardinality_constraints", {}) if isinstance(contract, dict) else {}
    if not join.get("join_requested"):
        return None
    join_type = str(join.get("join_type_hint") or "").strip().lower()
    if join_type not in {"left", "inner", "outer"}:
        return None
    keys = [str(key) for key in join.get("join_key_hints", []) or [] if str(key).strip()]
    if not keys:
        inferred = _infer_single_common_column(profile)
        if inferred:
            keys = [inferred]
    if not keys:
        return None
    return {
        "name": f"{join_type}_join",
        "capability": "join",
        "join_type": join_type,
        "keys": keys,
        "left_rows": cardinality.get("left_row_count"),
        "right_rows": cardinality.get("right_row_count"),
        "left_key_unique": bool(cardinality.get("left_key_unique_hint")),
        "right_key_unique": bool(cardinality.get("right_key_unique_hint")),
        "strict_row_preservation": bool(cardinality.get("strict_join_row_preservation_allowed")),
    }


def _build_sort_operator(contract: dict[str, Any]) -> dict[str, Any] | None:
    sort = contract.get("sort_constraints", {}) if isinstance(contract, dict) else {}
    columns = [str(column) for column in sort.get("sort_columns_hint", []) or [] if str(column).strip()]
    if not sort.get("sort_requested") or not columns:
        return None
    direction = str(sort.get("direction_hint") or "ascending").strip().lower()
    ascending = direction != "descending"
    return {
        "name": "stable_sort",
        "capability": "ranking",
        "columns": columns,
        "ascending": ascending,
    }


def _build_top_k_operator(contract: dict[str, Any]) -> dict[str, Any] | None:
    top_k = contract.get("top_k_constraints", {}) if isinstance(contract, dict) else {}
    k = top_k.get("k")
    if not top_k.get("top_k_requested") or not isinstance(k, int) or k < 0:
        return None
    mode = str(top_k.get("mode") or "top").strip().lower()
    return {
        "name": "top_k",
        "capability": "ranking",
        "k": k,
        "mode": mode,
    }


def _build_groupby_operator(
    *,
    contract: dict[str, Any],
    profile: dict[str, Any],
) -> dict[str, Any] | None:
    groupby = contract.get("groupby_constraints", {}) if isinstance(contract, dict) else {}
    if not groupby.get("groupby_requested"):
        return None
    keys = [str(key) for key in groupby.get("group_key_hints", []) or [] if str(key).strip()]
    if not keys:
        return None
    objective = str(contract.get("objective") or "")
    agg = _infer_aggregation(objective)
    mentioned = [str(column) for column in contract.get("mentioned_columns", []) or []]
    values = [column for column in mentioned if column not in keys]
    if not values and agg != "size":
        values = _numeric_columns(profile, exclude=set(keys))
    value_col = values[0] if values else ""
    if agg != "size" and not value_col:
        return None
    output_columns = (
        contract.get("schema_constraints", {})
        .get("exact_projection_columns", [])
        if isinstance(contract.get("schema_constraints", {}), dict)
        else []
    )
    non_key_outputs = [str(column) for column in output_columns if str(column) not in set(keys)]
    output_col = non_key_outputs[0] if non_key_outputs else ("count" if agg == "size" else f"{agg}_{value_col}")
    return {
        "name": "groupby_named_aggregation",
        "capability": "aggregation",
        "keys": keys,
        "value_column": value_col,
        "aggregation": agg,
        "output_column": output_col,
        "expected_rows": groupby.get("group_count_hint"),
    }


def _infer_aggregation(objective: str) -> str:
    lower = objective.lower()
    if any(word in lower for word in ("average", "avg", "mean")):
        return "mean"
    if any(word in lower for word in ("maximum", "highest", "max")):
        return "max"
    if any(word in lower for word in ("minimum", "lowest", "min")):
        return "min"
    if any(word in lower for word in ("count", "number of")):
        return "size"
    return "sum"


def _numeric_columns(profile: dict[str, Any], *, exclude: set[str]) -> list[str]:
    tables = profile.get("tables", []) if isinstance(profile, dict) else []
    first = tables[0] if tables and isinstance(tables[0], dict) else {}
    result: list[str] = []
    for column in first.get("columns", []) or []:
        if not isinstance(column, dict):
            continue
        name = str(column.get("name") or "")
        dtype = str(column.get("dtype") or "")
        if name and name not in exclude and re.search(r"int|float|double|decimal|number", dtype, re.I):
            result.append(name)
    return result


def _infer_single_common_column(profile: dict[str, Any]) -> str:
    tables = profile.get("tables", []) if isinstance(profile, dict) else []
    if len(tables) < 2:
        return ""
    left_cols = {
        str(column.get("name"))
        for column in tables[0].get("columns", []) or []
        if isinstance(column, dict) and column.get("name")
    }
    right_cols = {
        str(column.get("name"))
        for column in tables[1].get("columns", []) or []
        if isinstance(column, dict) and column.get("name")
    }
    common = sorted(left_cols & right_cols)
    return common[0] if len(common) == 1 else ""


def _render_operator_script(spec: dict[str, Any]) -> str:
    spec_json = json.dumps(spec, ensure_ascii=False, indent=2)
    return f'''# Auto-generated by DataFlow Table public operator runtime.
# Source: public TaskContract, WorkbookProfile, and PlanIR only.
import argparse
import json
from pathlib import Path

import pandas as pd


SPEC = json.loads(r"""{spec_json}""")


def read_table(path):
    path = Path(path)
    suffix = path.suffix.lower()
    if suffix == ".csv":
        return pd.read_csv(path)
    if suffix == ".tsv":
        return pd.read_csv(path, sep="\\t")
    if suffix in {{".xlsx", ".xls"}}:
        return pd.read_excel(path)
    if suffix == ".json":
        return pd.read_json(path)
    if suffix == ".jsonl":
        return pd.read_json(path, lines=True)
    raise ValueError(f"Unsupported input suffix: {{suffix}}")


def drop_helper_columns(df):
    helper_names = {{"_merge", "__index_level_0__"}}
    keep = [
        column
        for column in df.columns
        if str(column) not in helper_names and not str(column).startswith("Unnamed: ")
    ]
    return df.loc[:, keep].copy()


def require_columns(df, columns, context):
    missing = [column for column in columns if column not in df.columns]
    if missing:
        raise ValueError(f"{{context}} missing columns: {{missing}}; available={{list(df.columns)}}")


def apply_operator(df, op, frames):
    name = op["name"]
    if name.endswith("_join"):
        if len(frames) < 2:
            raise ValueError("join operator requires at least two input frames")
        right = frames[1]
        keys = op["keys"]
        require_columns(df, keys, "left join input")
        require_columns(right, keys, "right join input")
        out = pd.merge(df, right, how=op["join_type"], on=keys)
        left_rows = op.get("left_rows")
        right_rows = op.get("right_rows")
        if isinstance(left_rows, int) and isinstance(right_rows, int):
            if len(out) > left_rows * right_rows:
                raise ValueError("JOIN_CARTESIAN_BOUND_EXCEEDED")
        if op["join_type"] == "left" and op.get("strict_row_preservation"):
            if isinstance(left_rows, int) and len(out) < left_rows:
                raise ValueError("LEFT_JOIN_ROW_COUNT_TOO_LOW")
            if op.get("right_key_unique") and isinstance(left_rows, int) and len(out) != left_rows:
                raise ValueError("LEFT_JOIN_UNIQUE_RIGHT_ROW_COUNT_MISMATCH")
        if op["join_type"] == "inner" and (op.get("left_key_unique") or op.get("right_key_unique")):
            if isinstance(left_rows, int) and isinstance(right_rows, int) and len(out) > min(left_rows, right_rows):
                raise ValueError("INNER_JOIN_UNIQUE_KEY_BOUND_EXCEEDED")
        return out
    if name == "deduplicate_by_key":
        keys = op["keys"]
        require_columns(df, keys, "dedup input")
        out = df.drop_duplicates(subset=keys, keep=op.get("keep", "first"))
        expected = op.get("expected_rows")
        if isinstance(expected, int) and len(out) != expected:
            raise ValueError("DEDUP_ROW_COUNT_MISMATCH")
        return out
    if name == "groupby_named_aggregation":
        keys = op["keys"]
        require_columns(df, keys, "groupby input")
        agg = op["aggregation"]
        output_column = op["output_column"]
        if agg == "size":
            out = df.groupby(keys, dropna=False).size().reset_index(name=output_column)
        else:
            value_column = op["value_column"]
            require_columns(df, [value_column], "groupby value input")
            out = df.groupby(keys, dropna=False).agg(**{{output_column: (value_column, agg)}}).reset_index()
        expected = op.get("expected_rows")
        if isinstance(expected, int) and len(out) != expected:
            raise ValueError("GROUPBY_ROW_COUNT_MISMATCH")
        return out
    if name == "stable_sort":
        columns = op["columns"]
        require_columns(df, columns, "sort input")
        return df.sort_values(by=columns, ascending=op.get("ascending", True), kind="stable")
    if name == "top_k":
        k = op["k"]
        mode = op.get("mode", "top")
        if mode == "last":
            return df.tail(k)
        return df.head(k)
    if name == "exact_schema_projection":
        columns = op["columns"]
        require_columns(df, columns, "projection input")
        return df.loc[:, columns].copy()
    raise ValueError(f"Unknown operator: {{name}}")


def write_table(df, output_dir):
    output_root = Path(output_dir).resolve()
    output_root.mkdir(parents=True, exist_ok=True)
    filename = Path(SPEC["output"]["filename"]).name
    suffix = SPEC["output"]["suffix"].lower()
    path = output_root / filename
    if path.resolve().parent != output_root:
        raise ValueError("OUTPUT_OUTSIDE_DIR")
    if suffix == ".csv":
        df.to_csv(path, index=False)
    elif suffix == ".tsv":
        df.to_csv(path, sep="\\t", index=False)
    elif suffix in {{".xlsx", ".xls"}}:
        df.to_excel(path, index=False)
    elif suffix == ".json":
        df.to_json(path, orient="records", force_ascii=False)
    elif suffix == ".jsonl":
        df.to_json(path, orient="records", lines=True, force_ascii=False)
    else:
        raise ValueError(f"Unsupported output suffix: {{suffix}}")
    return path


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--input", nargs="+", required=True)
    parser.add_argument("--output_path_dir", required=True)
    args = parser.parse_args()

    frames = [read_table(path) for path in args.input]
    df = frames[0].copy()
    for op in SPEC["operators"]:
        df = apply_operator(df, op, frames)
    df = drop_helper_columns(df)
    output_path = write_table(df, args.output_path_dir)
    print(json.dumps({{"operator_runtime_output": str(output_path)}}, ensure_ascii=False))


if __name__ == "__main__":
    main()
'''
