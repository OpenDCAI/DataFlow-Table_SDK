"""Public-evidence execution routing for tabular physical plans.

The router selects an execution engine after semantic IR construction.  It is
deliberately cost-aware but never changes keys, filters, grain, or row-retention
semantics.  DuckDB is used as a relational lowering target; pandas and openpyxl
remain the boundary engines for positional transforms and workbook fidelity.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any


_WORKBOOK_SUFFIXES = {".xlsx", ".xlsm", ".xltx", ".xltm", ".xls"}
_SQL_OPERATORS = {"load", "filter", "join", "aggregate", "append", "project", "sort"}
_RELATIONAL_OPERATORS = {"filter", "join", "aggregate", "pivot", "append", "project", "sort"}
_RISK_ORDER = {"low": 0, "medium": 1, "high": 2, "critical": 3}


def _profile_shape(item: dict[str, Any]) -> tuple[int, int]:
    shape = item.get("shape") if isinstance(item.get("shape"), (list, tuple)) else []
    try:
        rows = max(0, int(shape[0])) if len(shape) >= 1 else 0
    except (TypeError, ValueError):
        rows = 0
    try:
        columns = max(0, int(shape[1])) if len(shape) >= 2 else len(item.get("columns") or [])
    except (TypeError, ValueError):
        columns = len(item.get("columns") or [])
    return rows, columns


def _input_summary(data_profiling: dict[str, Any] | None) -> dict[str, Any]:
    raw = data_profiling if isinstance(data_profiling, dict) else {}
    inputs = [item for item in raw.get("inputs") or [] if isinstance(item, dict)]
    total_rows = 0
    total_columns = 0
    total_bytes = 0
    suffixes: set[str] = set()
    for item in inputs:
        rows, columns = _profile_shape(item)
        total_rows += rows
        total_columns += columns
        try:
            total_bytes += max(0, int(item.get("memory_usage_bytes") or 0))
        except (TypeError, ValueError):
            pass
        suffix = Path(str(item.get("path") or "")).suffix.casefold()
        if suffix:
            suffixes.add(suffix)
    return {
        "input_count": len(inputs),
        "total_profiled_rows": total_rows,
        "total_profiled_columns": total_columns,
        "total_profiled_memory_bytes": total_bytes,
        "input_suffixes": sorted(suffixes),
        "has_workbook_input": bool(suffixes.intersection(_WORKBOOK_SUFFIXES)),
    }


def _node_risk(node: dict[str, Any]) -> str:
    physical = node.get("physical_plan") if isinstance(node.get("physical_plan"), dict) else {}
    risk = physical.get("risk") if isinstance(physical.get("risk"), dict) else {}
    value = str(risk.get("level") or "low").casefold()
    return value if value in _RISK_ORDER else "low"


def _duckdb_implementation(node: dict[str, Any]) -> str:
    operation = str(node.get("logical_operator") or "transform")
    risk = _node_risk(node)
    if operation == "join":
        physical = node.get("physical_plan") if isinstance(node.get("physical_plan"), dict) else {}
        if physical.get("entity_resolution_contract"):
            return "duckdb_sql_staged_entity_resolution_with_public_retention_and_match_coalescing"
        if risk in {"high", "critical"}:
            return "duckdb_sql_projected_join_with_cardinality_preflight_and_budget_guard"
        return "duckdb_sql_join_with_explicit_public_keys_and_cardinality_ledger"
    return {
        "load": "duckdb_read_csv_or_parquet_relation",
        "filter": "duckdb_sql_where_with_explicit_null_semantics",
        "aggregate": "duckdb_sql_group_by_with_named_projection",
        "append": "duckdb_sql_union_by_name_with_public_schema_alignment",
        "project": "duckdb_sql_ordered_select_projection",
        "sort": "duckdb_sql_order_by_with_explicit_null_order",
    }.get(operation, "duckdb_sql_relational_lowering")


def _route_node(
    node: dict[str, Any],
    *,
    relational_route: bool,
    workbook_native: bool,
) -> dict[str, Any]:
    operation = str(node.get("logical_operator") or "transform")
    risk = _node_risk(node)
    if operation == "workbook_edit" or (workbook_native and operation == "format"):
        engine = "openpyxl"
        implementation = "openpyxl_targeted_workbook_edit_preserving_unmodified_cells"
        reason = "workbook structure, formulas, styles, and untouched ranges require workbook-native mutation"
    elif relational_route and operation in _SQL_OPERATORS:
        engine = "duckdb_sql"
        implementation = _duckdb_implementation(node)
        reason = "relational operator is SQL-lowerable and the public profile indicates multi-stage or resource risk"
    else:
        engine = "pandas"
        implementation = str(
            (node.get("physical_plan") or {}).get("implementation")
            or "vectorized_pandas_public_contract_lowering"
        )
        if operation == "concat_columns":
            reason = "horizontal concatenation is positional and must not become a relational join"
        elif operation in {"split", "map_values", "fill_missing", "derive", "format", "pivot"}:
            reason = "operator has direct vectorized or shape-sensitive pandas semantics"
        else:
            reason = "profiled workload is bounded enough for direct in-memory execution"
    return {
        "node_id": node.get("node_id"),
        "operation": operation,
        "engine": engine,
        "physical_implementation": implementation,
        "risk": risk,
        "mandatory": bool(risk in {"high", "critical"} and engine == "duckdb_sql"),
        "reason": reason,
        "boundary_contract": (
            "keep the relation in DuckDB; materialize to pandas only after public projection and cardinality checks"
            if engine == "duckdb_sql"
            else "consume the preceding result at the exact public row grain and ordered schema"
        ),
    }


def build_execution_route(
    *,
    task_objective: str,
    data_profiling: dict[str, Any] | None,
    tabular_ir: dict[str, Any],
    logical_plan: list[dict[str, Any]],
) -> dict[str, Any]:
    """Choose engines from public workload shape and physical-plan risk."""

    summary = _input_summary(data_profiling)
    operations = [str(node.get("logical_operator") or "transform") for node in logical_plan]
    join_count = operations.count("join")
    relational_count = sum(operation in _RELATIONAL_OPERATORS for operation in operations)
    entity_resolution_count = sum(
        bool((node.get("physical_plan") or {}).get("entity_resolution_contract"))
        for node in logical_plan
    )
    max_risk = max((_node_risk(node) for node in logical_plan), key=lambda item: _RISK_ORDER[item], default="low")
    workbook_native = bool(summary["has_workbook_input"] and any(op in {"workbook_edit", "format"} for op in operations))

    factors: list[str] = []
    relational_route = False
    if max_risk in {"high", "critical"}:
        relational_route = True
        factors.append(f"selected join risk is {max_risk}")
    if join_count >= 2:
        relational_route = True
        factors.append(f"multi-join pipeline contains {join_count} joins")
    if entity_resolution_count:
        relational_route = True
        factors.append("staged entity resolution requires bounded relational matching and unmatched-row preservation")
    if summary["input_count"] >= 3 and relational_count >= 2:
        relational_route = True
        factors.append("three or more inputs feed a relational pipeline")
    if summary["total_profiled_rows"] >= 500_000:
        relational_route = True
        factors.append("profiled input rows exceed the in-memory direct-route threshold")
    if summary["total_profiled_memory_bytes"] >= 256_000_000:
        relational_route = True
        factors.append("profiled input memory exceeds the in-memory direct-route threshold")

    node_routes = [
        _route_node(node, relational_route=relational_route, workbook_native=workbook_native)
        for node in logical_plan
    ]
    engines = {str(item["engine"]) for item in node_routes}
    if workbook_native and engines.issubset({"openpyxl", "pandas"}) and "openpyxl" in engines:
        mode = "workbook_native"
        primary_engine = "openpyxl"
    elif "duckdb_sql" in engines and len(engines) == 1:
        mode = "duckdb_relational"
        primary_engine = "duckdb_sql"
    elif "duckdb_sql" in engines:
        mode = "hybrid_relational"
        primary_engine = "duckdb_sql+pandas" + ("+openpyxl" if "openpyxl" in engines else "")
    else:
        mode = "direct_in_memory"
        primary_engine = "openpyxl" if "openpyxl" in engines else "pandas"

    if not factors:
        factors.append("bounded public profile and no high-risk relational materialization")
    return {
        "schema_version": "dataflow.sdk_execution_route.v1",
        "stage": "physical_planning",
        "mode": mode,
        "primary_engine": primary_engine,
        "decision_factors": factors,
        "workload_summary": {
            **summary,
            "operation_count": len(operations),
            "relational_operation_count": relational_count,
            "join_count": join_count,
            "entity_resolution_count": entity_resolution_count,
            "maximum_selected_join_risk": max_risk,
        },
        "node_routes": node_routes,
        "required_packages": sorted(
            package
            for package, required in {
                "duckdb": "duckdb_sql" in engines,
                "pandas": "pandas" in engines,
                "openpyxl": "openpyxl" in engines,
            }.items()
            if required
        ),
        "materialization_contract": {
            "keep_relational_intermediates_lazy": "duckdb_sql" in engines,
            "pandas_boundary": "after public projection, row-grain check, and estimated-result budget check",
            "workbook_boundary": "write only the public target cells/ranges and preserve untouched workbook state",
            "temporary_storage": "use an output-local DuckDB temporary directory for spillable relational stages",
        },
        "fallback_policy": (
            "A mandatory DuckDB node may use pandas only when a public cardinality preflight proves the materialization bounded; "
            "record the estimate and preserve the same logical plan."
        ),
        "policy": {
            "public_data_only": True,
            "engine_choice_cannot_change_semantics": True,
            "sql_cannot_add_keys_filters_deduplication_or_aggregation": True,
            "duckdb_does_not_authorize_unbounded_output": True,
        },
    }


def attach_execution_route(
    logical_plan: list[dict[str, Any]],
    execution_route: dict[str, Any],
) -> None:
    """Attach route decisions to physical nodes in place."""

    by_node = {
        str(item.get("node_id") or ""): item
        for item in execution_route.get("node_routes") or []
        if isinstance(item, dict)
    }
    for node in logical_plan:
        route = by_node.get(str(node.get("node_id") or ""))
        if not route:
            continue
        physical = node.get("physical_plan") if isinstance(node.get("physical_plan"), dict) else {}
        original = str(physical.get("implementation") or "")
        physical["engine"] = route.get("engine")
        physical["implementation"] = route.get("physical_implementation")
        physical["route_reason"] = route.get("reason")
        physical["boundary_contract"] = route.get("boundary_contract")
        physical["route_mandatory"] = bool(route.get("mandatory"))
        if original and original != physical["implementation"]:
            physical["semantics_equivalent_fallback"] = original
        node["physical_plan"] = physical
