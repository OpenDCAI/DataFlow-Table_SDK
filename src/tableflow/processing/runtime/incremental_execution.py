from __future__ import annotations

import ast
import asyncio
import copy
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import pandas as pd

from .model_router import call_openai_compatible_response, is_openai_compatible_model
from .models import SDKProcessingPayload


_BARRIER_OPERATORS = {
    "join",
    "aggregate",
    "pivot",
    "append",
    "filter",
    "sort",
    "reorder_rows",
    "reorder_columns",
    "project",
}
_FAST_OPERATORS = {
    "map_values",
    "fill_missing",
    "derive",
    "format",
    "split",
    "bucketize",
}
_FUSIBLE_OPERATORS = _FAST_OPERATORS | {
    "filter",
    "project",
    "reorder_columns",
    "reorder_rows",
    "sort",
}
_LINEAGE_REBINDING_OPERATORS = {
    "append",
    "concat_columns",
    "join",
    "pivot",
}
_ALLOWED_IMPORT_ROOTS = {
    "collections",
    "datetime",
    "decimal",
    "functools",
    "itertools",
    "math",
    "numpy",
    "pandas",
    "re",
    "statistics",
}
_FORBIDDEN_CALL_NAMES = {
    "compile",
    "eval",
    "exec",
    "globals",
    "input",
    "locals",
    "open",
    "__import__",
}
_FORBIDDEN_ATTRS = {
    "read_csv",
    "read_excel",
    "read_feather",
    "read_json",
    "read_parquet",
    "read_pickle",
    "to_csv",
    "to_excel",
    "to_feather",
    "to_json",
    "to_parquet",
    "to_pickle",
}
_CODE_FENCE_RE = re.compile(r"```(?:python|py)?\s*(.*?)```", re.IGNORECASE | re.DOTALL)


@dataclass
class IncrementalRouteDecision:
    enabled: bool
    mode: str
    modality: str
    node_count: int
    high_risk_nodes: list[str] = field(default_factory=list)
    reason: str = ""


@dataclass
class IncrementalStepSpec:
    index: int
    node_id: str
    source_rule: str
    source_text: str
    dependencies: list[str]
    state_id: str
    input_ids: list[str]
    operations: list[str]
    primary_operation: str
    barrier: bool
    model: str
    ir_node: dict[str, Any]
    optimizer_node: dict[str, Any]
    binding_metadata: dict[str, Any] = field(default_factory=dict)
    logical_node_ids: list[str] = field(default_factory=list)

    def operation_plan_item(self) -> dict[str, Any]:
        return {
            "step": self.index,
            "node_id": self.node_id,
            "operation": self.primary_operation,
            "operations": self.operations,
            "inputs": self.dependencies,
            "state_id": self.state_id,
            "barrier": self.barrier,
            "model": self.model,
            "binding": self.binding_metadata,
            "logical_node_ids": self.logical_node_ids or [self.node_id],
            "why": self.source_text,
        }


@dataclass
class IncrementalPipelineResult:
    success: bool
    payload: SDKProcessingPayload | None
    report: dict[str, Any]
    transcript: list[dict[str, Any]] = field(default_factory=list)
    usage: dict[str, Any] = field(default_factory=dict)
    duration_ms: int = 0


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        return default


def _env_flag(name: str, default: bool = False) -> bool:
    raw = os.getenv(name, "1" if default else "0").strip().casefold()
    return raw in {"1", "true", "yes", "on", "enabled"}


def requires_original_value_access(source_text: str) -> bool:
    return re.search(
        r"\b(?:based\s+on|using|from)\s+(?:the\s+)?(?:original|raw|source|pre[- ]?transform(?:ation)?)\b"
        r"|\b(?:original|raw|source)\s+[A-Za-z_][A-Za-z0-9_.]*\s+values?\b",
        source_text or "",
        re.IGNORECASE,
    ) is not None


def decide_incremental_route(
    *,
    tabular_ir: dict[str, Any],
    model: str,
    mode: str | None = None,
) -> IncrementalRouteDecision:
    resolved_mode = str(mode or os.getenv("DF_PROCESSING_SDK_INCREMENTAL_EXECUTION", "off")).strip().casefold()
    if resolved_mode not in {"off", "auto", "force"}:
        resolved_mode = "auto"
    modality = str(tabular_ir.get("modality") or "").casefold()
    nodes = [item for item in tabular_ir.get("nodes") or [] if isinstance(item, dict)]
    high_risk = [
        str(item.get("node_id") or "")
        for item in nodes
        if set(str(op) for op in item.get("operations") or []) & _BARRIER_OPERATORS
    ]
    if resolved_mode == "off":
        return IncrementalRouteDecision(False, resolved_mode, modality, len(nodes), high_risk, "disabled_by_config")
    if modality != "csv":
        return IncrementalRouteDecision(False, resolved_mode, modality, len(nodes), high_risk, "csv_only_initial_route")
    if not nodes:
        return IncrementalRouteDecision(False, resolved_mode, modality, 0, high_risk, "no_ir_nodes")
    if not is_openai_compatible_model(model):
        return IncrementalRouteDecision(False, resolved_mode, modality, len(nodes), high_risk, "model_transport_not_supported")
    min_nodes = max(2, _env_int("DF_PROCESSING_SDK_INCREMENTAL_MIN_NODES", 4))
    # LATENCY OPTIMIZATION: resolved structural tasks can bypass the model;
    # other single-node tasks avoid incremental process/checkpoint overhead.
    single_operations = set(str(item) for item in (nodes[0].get("operations") or [])) if len(nodes) == 1 else set()
    if (
        resolved_mode == "auto"
        and single_operations
        and single_operations.issubset({"project", "reorder_columns"})
    ):
        return IncrementalRouteDecision(
            True,
            resolved_mode,
            modality,
            len(nodes),
            high_risk,
            "deterministic_structural_candidate",
        )
    # Incremental compilation only pays for itself when there is a pipeline to
    # decompose. A single join/filter/pivot still benefits from the optimizer
    # contract, but an extra model call and checkpoint process add no isolation.
    if resolved_mode == "auto" and len(nodes) == 1:
        return IncrementalRouteDecision(False, resolved_mode, modality, len(nodes), high_risk, "single_node_direct_route")
    if resolved_mode == "auto" and len(nodes) < min_nodes and not high_risk:
        return IncrementalRouteDecision(False, resolved_mode, modality, len(nodes), high_risk, "simple_task_direct_route")
    return IncrementalRouteDecision(True, resolved_mode, modality, len(nodes), high_risk, "complex_or_risky_csv")


def _optimizer_nodes(optimizer_plan: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {
        str(item.get("node_id") or ""): item
        for item in optimizer_plan.get("logical_plan") or []
        if isinstance(item, dict) and item.get("node_id")
    }


def _dedupe_refs(values: list[str]) -> list[str]:
    return list(dict.fromkeys(item for item in values if item))


def _explicit_rule_refs(source_text: str) -> list[str]:
    matches: list[tuple[int, str]] = []
    for match in re.finditer(
        r"(?:result\s+of\s+rule|rule)\s*(\d+)(?:\s+result)?",
        source_text or "",
        re.IGNORECASE,
    ):
        matches.append((match.start(), f"rule_{match.group(1)}"))
    return _dedupe_refs([item for _, item in sorted(matches)])


def _qualified_raw_input_ids(source_text: str) -> set[str]:
    result: set[str] = set()
    patterns = (
        r"\b(?:raw|original|unmodified|initial|source)\s+(?:table\s+)?input\s*(\d+)\b",
        r"\binput\s*(\d+)\b[^.\n,;]{0,60}\b(?:raw|original|unmodified|source)\s+(?:table|rows?|records?|values?)\b",
        r"\b(?:from|using|based\s+on)\s+(?:the\s+)?(?:raw|original|unmodified|source)\s+(?:table\s+)?input\s*(\d+)\b",
    )
    for pattern in patterns:
        result.update(f"input{match.group(1)}" for match in re.finditer(pattern, source_text or "", re.IGNORECASE))
    return result


def _raw_state_input_ids(source_text: str) -> set[str]:
    result: set[str] = set()
    patterns = (
        r"\b(?:restart|start\s+over|re-?read|reload)\s+(?:from|with)?\s*(?:the\s+)?"
        r"(?:raw|original|unmodified|source)\s+(?:table\s+)?input\s*(\d+)\b",
        r"\b(?:filter|sort|transform|process|clean|normalize|standardize|project|select)\s+"
        r"(?:the\s+)?(?:raw|original|unmodified|source)\s+(?:table\s+)?input\s*(\d+)\b",
    )
    for pattern in patterns:
        result.update(f"input{match.group(1)}" for match in re.finditer(pattern, source_text or "", re.IGNORECASE))
    return result


def _retained_reference(source_text: str, candidates: list[str]) -> str:
    candidate_set = set(candidates)
    patterns = (
        r"\b(?:keep|retain|preserve)(?:ing)?\s+(?:all\s+)?(?:rows?|records?|columns?)?\s*"
        r"from\s+(?:the\s+)?(?:result\s+of\s+)?rule\s*(\d+)(?:\s+result)?",
        r"\b(?:keep|retain|preserve)(?:ing)?\s+(?:all\s+)?(?:rows?|records?|columns?)?\s*"
        r"from\s+(?:the\s+)?input\s*(\d+)",
    )
    for index, pattern in enumerate(patterns):
        matches = list(re.finditer(pattern, source_text or "", re.IGNORECASE))
        for match in reversed(matches):
            candidate = f"rule_{match.group(1)}" if index == 0 else f"input{match.group(1)}"
            if candidate in candidate_set:
                return candidate
    return ""


def _target_input_id(source_text: str, candidates: list[str]) -> str:
    candidate_set = set(candidates)
    patterns = (
        r"\b(?:filter|sort|reorder|normalize|standardize|clean|correct|detect|transform|convert|fill|"
        r"replace|update|modify|aggregate|group|pivot|project|select|deduplicate)\b"
        r"[^.\n]{0,180}?\binput\s*(\d+)\b",
        r"\b(?:fields?|columns?|values?|rows?|records?)\b[^.\n]{0,100}?"
        r"\b(?:in|of|from|on)\s+(?:the\s+)?input\s*(\d+)\b",
        r"\binput\s*(\d+)\b[^.\n]{0,80}?\b(?:where|whose|with\s+values?|to\s+be)\b",
    )
    for pattern in patterns:
        matches: list[tuple[int, str]] = []
        for match in re.finditer(pattern, source_text or "", re.IGNORECASE):
            candidate = f"input{match.group(1)}"
            if candidate in candidate_set:
                matches.append((match.start(), candidate))
        if matches:
            return max(matches)[1]
    return ""


def _side_input_ids(source_text: str, candidates: list[str]) -> set[str]:
    result: set[str] = set()
    text = source_text or ""
    for match in re.finditer(r"\binput\s*(\d+)\b", text, re.IGNORECASE):
        candidate = f"input{match.group(1)}"
        if candidate not in candidates:
            continue
        context = text[max(0, match.start() - 120) : match.end() + 40]
        if re.search(
            r"\b(?:according\s+to|mapping|lookup|list|rules?|order|pairs?|thresholds?|defaults?|"
            r"defined|specified|provided)\b",
            context,
            re.IGNORECASE,
        ):
            result.add(candidate)
    return result


def _choose_current_reference(
    *,
    node: dict[str, Any],
    dependencies: list[str],
    optimizer_current: str,
) -> tuple[str, str]:
    source_text = str(node.get("source_text") or "")
    raw_inputs = [item for item in dependencies if item.startswith("input")]
    rule_dependencies = [item for item in dependencies if item.startswith("rule_")]
    retained = _retained_reference(source_text, dependencies)
    if retained:
        return retained, "public_retention_target"
    explicit_rules = [item for item in _explicit_rule_refs(source_text) if item in rule_dependencies]
    if optimizer_current in explicit_rules:
        return optimizer_current, "optimizer_explicit_rule_target"
    if len(explicit_rules) == 1:
        return explicit_rules[0], "single_explicit_rule_result"
    target_input = _target_input_id(source_text, raw_inputs)
    if target_input:
        return target_input, "public_operation_target"
    if optimizer_current in rule_dependencies:
        return optimizer_current, "optimizer_rule_target"
    if rule_dependencies:
        return rule_dependencies[-1], "latest_explicit_rule_dependency"
    non_side = [item for item in raw_inputs if item not in _side_input_ids(source_text, raw_inputs)]
    if optimizer_current in non_side:
        return optimizer_current, "optimizer_non_side_input"
    if non_side:
        return non_side[0], "first_non_side_input"
    if optimizer_current in dependencies:
        return optimizer_current, "optimizer_fallback"
    return (dependencies[0], "first_dependency_fallback") if dependencies else ("", "no_dependency")


def _sanitize_optimizer_binding(
    *,
    optimizer_node: dict[str, Any],
    state_id: str,
    dependencies: list[str],
    schema_tainted: bool,
    ir_node: dict[str, Any],
) -> dict[str, Any]:
    resolved = copy.deepcopy(optimizer_node) if isinstance(optimizer_node, dict) else {}
    schema_contract = resolved.get("schema_contract")
    if not isinstance(schema_contract, dict):
        return resolved
    schema_contract["current_input"] = state_id
    schema_contract["side_inputs"] = [item for item in dependencies if item != state_id]
    if not schema_tainted:
        return resolved
    schema_contract.pop("ordered_schema_before", None)
    projection = ir_node.get("parameters") if isinstance(ir_node.get("parameters"), dict) else {}
    projection = projection.get("projection") if isinstance(projection.get("projection"), dict) else {}
    explicit_projection = [str(item) for item in projection.get("ordered_columns") or []]
    if str(ir_node.get("primary_operation") or "") == "project" and explicit_projection:
        schema_contract["ordered_schema_after"] = explicit_projection
        schema_contract["schema_status"] = "resolved_from_public_projection"
    else:
        schema_contract.pop("ordered_schema_after", None)
        schema_contract["schema_status"] = "runtime_profile_required_after_lineage_rebind"
    schema_contract["lineage_binding_override"] = True
    return resolved


def build_incremental_plan(
    *,
    tabular_ir: dict[str, Any],
    optimizer_plan: dict[str, Any],
    primary_model: str,
    fast_model: str,
) -> list[IncrementalStepSpec]:
    optimizer_by_id = _optimizer_nodes(optimizer_plan)
    known_node_ids = {
        str(item.get("node_id") or "")
        for item in tabular_ir.get("nodes") or []
        if isinstance(item, dict)
    }
    completed: set[str] = set()
    latest_version_by_input: dict[str, str] = {}
    lineage_roots_by_ref: dict[str, set[str]] = {}
    canonical_root_by_ref: dict[str, str] = {}
    schema_tainted_nodes: set[str] = set()
    steps: list[IncrementalStepSpec] = []
    for index, node in enumerate(tabular_ir.get("nodes") or [], start=1):
        if not isinstance(node, dict):
            continue
        node_id = str(node.get("node_id") or f"op_{index}")
        original_dependencies = [str(item) for item in node.get("dependencies") or []]
        unresolved = [item for item in original_dependencies if item in known_node_ids and item not in completed]
        if unresolved:
            raise ValueError(f"incremental IR is not topological at {node_id}: {unresolved}")
        optimizer_node = optimizer_by_id.get(node_id, {})
        schema_contract = optimizer_node.get("schema_contract") if isinstance(optimizer_node, dict) else {}
        optimizer_current = str((schema_contract or {}).get("current_input") or "")
        original_current, binding_reason = _choose_current_reference(
            node=node,
            dependencies=original_dependencies,
            optimizer_current=optimizer_current,
        )
        operations = [str(item) for item in node.get("operations") or [node.get("primary_operation") or "transform"]]
        primary_operation = str(node.get("primary_operation") or operations[0])
        source_text = str(node.get("source_text") or "")
        raw_state_inputs = _raw_state_input_ids(source_text)
        qualified_raw_inputs = _qualified_raw_input_ids(source_text)
        target_input = original_current if original_current.startswith("input") else _target_input_id(
            source_text,
            [item for item in original_dependencies if item.startswith("input")],
        )
        substitutions: dict[str, str] = {}
        dependencies: list[str] = []
        for dependency in original_dependencies:
            resolved_dependency = dependency
            eligible_for_latest = (
                dependency == target_input
                or primary_operation in _LINEAGE_REBINDING_OPERATORS
                or (dependency == original_current and dependency.startswith("input"))
            )
            if (
                dependency.startswith("input")
                and dependency not in raw_state_inputs
                and eligible_for_latest
                and dependency in latest_version_by_input
            ):
                resolved_dependency = latest_version_by_input[dependency]
                substitutions[dependency] = resolved_dependency
            dependencies.append(resolved_dependency)
        dependencies = _dedupe_refs(dependencies)
        state_id = substitutions.get(original_current, original_current)
        if state_id not in dependencies and state_id:
            dependencies.insert(0, state_id)
        state_canonical_root = canonical_root_by_ref.get(state_id, state_id if state_id.startswith("input") else "")
        raw_access_inputs = set(qualified_raw_inputs)
        if requires_original_value_access(source_text) and not raw_access_inputs and state_canonical_root:
            raw_access_inputs.add(state_canonical_root)
        for input_id in sorted(raw_access_inputs):
            if input_id not in dependencies:
                dependencies.append(input_id)
        input_ids = [item for item in dependencies if item.startswith("input")]
        dependency_lineage_roots: set[str] = set()
        for dependency in dependencies:
            if dependency.startswith("input"):
                dependency_lineage_roots.add(dependency)
            else:
                dependency_lineage_roots.update(lineage_roots_by_ref.get(dependency, set()))
        state_lineage_roots = set(lineage_roots_by_ref.get(state_id, set()))
        if state_id.startswith("input"):
            state_lineage_roots.add(state_id)
        canonical_root = canonical_root_by_ref.get(state_id, state_id if state_id.startswith("input") else "")
        if not canonical_root and state_lineage_roots:
            canonical_root = sorted(state_lineage_roots)[0]
        if not canonical_root and dependency_lineage_roots:
            canonical_root = sorted(dependency_lineage_roots)[0]
        lineage_rebound = bool(set(operations) & _LINEAGE_REBINDING_OPERATORS)
        output_lineage_roots = (
            dependency_lineage_roots if lineage_rebound else state_lineage_roots
        )
        inherited_schema_taint = any(item in schema_tainted_nodes for item in dependencies)
        binding_changed = bool(substitutions) or bool(optimizer_current and optimizer_current != state_id)
        schema_tainted = inherited_schema_taint or binding_changed
        resolved_optimizer_node = _sanitize_optimizer_binding(
            optimizer_node=optimizer_node,
            state_id=state_id,
            dependencies=dependencies,
            schema_tainted=schema_tainted,
            ir_node=node,
        )
        barrier = bool(set(operations) & _BARRIER_OPERATORS)
        use_fast = (
            _env_flag("DF_PROCESSING_SDK_INCREMENTAL_FAST_STEPS", True)
            and bool(fast_model)
            and is_openai_compatible_model(fast_model)
            and set(operations).issubset(_FAST_OPERATORS)
        )
        steps.append(
            IncrementalStepSpec(
                index=index,
                node_id=node_id,
                source_rule=str(node.get("source_rule") or node_id),
                source_text=source_text,
                dependencies=dependencies,
                state_id=state_id,
                input_ids=input_ids,
                operations=operations,
                primary_operation=primary_operation,
                barrier=barrier,
                model=fast_model if use_fast else primary_model,
                ir_node=node,
                optimizer_node=resolved_optimizer_node,
                binding_metadata={
                    "original_dependencies": original_dependencies,
                    "resolved_dependencies": dependencies,
                    "original_current": original_current,
                    "state_id": state_id,
                    "selection_reason": binding_reason,
                    "latest_version_substitutions": substitutions,
                    "raw_access_inputs": sorted(raw_access_inputs),
                    "raw_state_inputs": sorted(raw_state_inputs),
                    "dependency_lineage_roots": sorted(dependency_lineage_roots),
                    "state_lineage_roots": sorted(state_lineage_roots),
                    "output_lineage_roots": sorted(output_lineage_roots),
                    "lineage_roots": sorted(output_lineage_roots),
                    "lineage_rebound": lineage_rebound,
                    "canonical_root": canonical_root,
                    "schema_tainted": schema_tainted,
                },
                logical_node_ids=[node_id],
            )
        )
        lineage_roots_by_ref[node_id] = output_lineage_roots
        canonical_root_by_ref[node_id] = canonical_root
        for root in output_lineage_roots:
            latest_version_by_input[root] = node_id
        if schema_tainted:
            schema_tainted_nodes.add(node_id)
        completed.add(node_id)
    return steps


def _combined_row_contract(steps: list[IncrementalStepSpec]) -> tuple[str, str]:
    rowsets = {str(step.ir_node.get("rowset_semantics") or "") for step in steps}
    cardinalities = {str(step.ir_node.get("cardinality_expectation") or "") for step in steps}
    if rowsets & {"row_expanding", "append"} or cardinalities & {"greater_or_equal", "expanding"}:
        return "row_expanding", "greater_or_equal"
    if rowsets & {"row_reducing", "filtering"} or cardinalities & {"less_or_equal", "reducing"}:
        return "row_reducing", "less_or_equal"
    if rowsets and rowsets <= {"", "row_preserving"} and cardinalities <= {"", "equal"}:
        return "row_preserving", "equal"
    return "", ""


def _combined_column_contract(steps: list[IncrementalStepSpec]) -> tuple[list[str], list[str], list[str]]:
    columns_read: list[str] = []
    created: list[str] = []
    removed: list[str] = []
    for step in steps:
        columns_read.extend(str(item) for item in step.ir_node.get("columns_read") or [])
        for column in (str(item) for item in step.ir_node.get("columns_removed") or []):
            if column in created:
                created.remove(column)
            elif column not in removed:
                removed.append(column)
        for column in (str(item) for item in step.ir_node.get("columns_created") or []):
            if column in removed:
                removed.remove(column)
            if column not in created:
                created.append(column)
    return _dedupe_refs(columns_read), created, removed


def _fuse_step_group(group: list[IncrementalStepSpec], *, physical_index: int) -> IncrementalStepSpec:
    if len(group) == 1:
        step = copy.deepcopy(group[0])
        step.index = physical_index
        if not step.logical_node_ids:
            step.logical_node_ids = [step.node_id]
        return step

    internal_ids = {step.node_id for step in group}
    dependencies = _dedupe_refs(
        [
            dependency
            for step in group
            for dependency in step.dependencies
            if dependency not in internal_ids
        ]
    )
    state_id = group[0].state_id
    if state_id and state_id not in dependencies:
        dependencies.insert(0, state_id)
    input_ids = _dedupe_refs(
        [item for step in group for item in step.input_ids if item not in internal_ids]
    )
    operations = _dedupe_refs([item for step in group for item in step.operations])
    logical_node_ids = [item for step in group for item in (step.logical_node_ids or [step.node_id])]
    rowset, cardinality = _combined_row_contract(group)
    columns_read, columns_created, columns_removed = _combined_column_contract(group)
    final = group[-1]
    ir_node = copy.deepcopy(final.ir_node)
    ir_node.update(
        {
            "node_id": final.node_id,
            "source_rule": "+".join(step.source_rule for step in group),
            "source_text": "\n".join(
                f"[{step.source_rule}] {step.source_text}" for step in group
            ),
            "dependencies": dependencies,
            "operations": operations,
            "primary_operation": "fused_transform",
            "parameters": {
                "fused_rules": [
                    {
                        "node_id": step.node_id,
                        "source_rule": step.source_rule,
                        "source_text": step.source_text,
                        "operations": step.operations,
                    }
                    for step in group
                ]
            },
            "columns_read": columns_read,
            "columns_created": columns_created,
            "columns_removed": columns_removed,
            "rowset_semantics": rowset,
            "cardinality_expectation": cardinality,
        }
    )
    optimizer_node = copy.deepcopy(final.optimizer_node)
    schema_contract = optimizer_node.get("schema_contract")
    if not isinstance(schema_contract, dict):
        schema_contract = {}
        optimizer_node["schema_contract"] = schema_contract
    first_schema = group[0].optimizer_node.get("schema_contract")
    first_schema = first_schema if isinstance(first_schema, dict) else {}
    schema_contract["current_input"] = state_id
    schema_contract["side_inputs"] = [item for item in dependencies if item != state_id]
    if first_schema.get("ordered_schema_before"):
        schema_contract["ordered_schema_before"] = first_schema["ordered_schema_before"]
    barrier_model = next((step.model for step in group if step.barrier), group[0].model)
    return IncrementalStepSpec(
        index=physical_index,
        node_id=final.node_id,
        source_rule="+".join(step.source_rule for step in group),
        source_text=str(ir_node["source_text"]),
        dependencies=dependencies,
        state_id=state_id,
        input_ids=input_ids,
        operations=operations,
        primary_operation="fused_transform",
        barrier=any(step.barrier for step in group),
        model=barrier_model,
        ir_node=ir_node,
        optimizer_node=optimizer_node,
        binding_metadata={
            "physical_optimization": "linear_operator_fusion",
            "logical_node_ids": logical_node_ids,
            "state_id": state_id,
            "resolved_dependencies": dependencies,
            "logical_bindings": [step.binding_metadata for step in group],
        },
        logical_node_ids=logical_node_ids,
    )


def _small_parameter_model(model: str) -> bool:
    sizes = [
        float(item)
        for item in re.findall(
            r"(?<![\d.])(\d+(?:\.\d+)?)b(?![a-z])",
            model or "",
            re.IGNORECASE,
        )
    ]
    return bool(sizes) and max(sizes) <= 30.0


def _external_raw_inputs(group: list[IncrementalStepSpec]) -> set[str]:
    internal_ids = {step.node_id for step in group}
    return {
        dependency
        for step in group
        for dependency in step.dependencies
        if dependency.startswith("input") and dependency not in internal_ids
    }


def optimize_incremental_steps(
    steps: list[IncrementalStepSpec],
    *,
    enabled: bool = True,
    max_fused_nodes: int = 3,
) -> list[IncrementalStepSpec]:
    """Fuse safe linear operators while preserving the public logical DAG.

    LATENCY OPTIMIZATION: fewer physical stages mean fewer provider calls and
    worker launches. Fusion stops at branches, barriers, or ambiguous inputs.
    """

    if not steps:
        return []
    if not enabled or max_fused_nodes < 2:
        return [
            _fuse_step_group([step], physical_index=index)
            for index, step in enumerate(steps, start=1)
        ]
    consumer_counts: dict[str, int] = {step.node_id: 0 for step in steps}
    for step in steps:
        for dependency in step.dependencies:
            if dependency in consumer_counts:
                consumer_counts[dependency] += 1
    groups: list[list[IncrementalStepSpec]] = []
    index = 0
    while index < len(steps):
        group = [steps[index]]
        group_limit = min(max_fused_nodes, 2) if _small_parameter_model(group[0].model) else max_fused_nodes
        while index + len(group) < len(steps) and len(group) < group_limit:
            current = group[-1]
            candidate = steps[index + len(group)]
            if candidate.state_id != current.node_id or consumer_counts.get(current.node_id, 0) != 1:
                break
            combined_operations = {
                operation
                for step in [*group, candidate]
                for operation in step.operations
            }
            if not combined_operations or not combined_operations.issubset(_FUSIBLE_OPERATORS):
                break
            prospective = [*group, candidate]
            initial_state = prospective[0].state_id
            side_inputs = _external_raw_inputs(prospective)
            if initial_state.startswith("input"):
                side_inputs.discard(initial_state)
            # Multiple independent lookup tables in one generated function
            # materially increase binding omissions on smaller models. Keep
            # those joins/enrichments as separately validated physical stages.
            if len(side_inputs) > 1:
                break
            group.append(candidate)
        groups.append(group)
        index += len(group)
    return [
        _fuse_step_group(group, physical_index=physical_index)
        for physical_index, group in enumerate(groups, start=1)
    ]


def deterministic_step_code(step: IncrementalStepSpec) -> tuple[str, str] | None:
    """Lower fully resolved structural operators without a model call.

    LATENCY OPTIMIZATION: this path is public-schema gated and fails closed if
    an expected column is absent, so it cannot silently guess a projection.
    """

    if len(step.logical_node_ids or [step.node_id]) != 1:
        return None
    operations = set(step.operations)
    if not operations or not operations.issubset({"project", "reorder_columns"}):
        return None
    schema_contract = step.optimizer_node.get("schema_contract")
    schema_contract = schema_contract if isinstance(schema_contract, dict) else {}
    ordered_columns = [str(item) for item in schema_contract.get("ordered_schema_after") or []]
    if str(schema_contract.get("schema_status") or "") != "resolved" or not ordered_columns:
        return None
    code = (
        "def apply_step(state, inputs, deps):\n"
        "    if state is None:\n"
        "        raise ValueError('resolved projection requires a state DataFrame')\n"
        f"    ordered_columns = {ordered_columns!r}\n"
        "    missing = [column for column in ordered_columns if column not in state.columns]\n"
        "    if missing:\n"
        "        raise KeyError(f'resolved projection missing upstream columns: {missing}')\n"
        "    return state.loc[:, ordered_columns].copy()\n"
    )
    return code, "resolved_schema_projection"


def _extract_code(text: str) -> str:
    matches = _CODE_FENCE_RE.findall(text or "")
    if matches:
        return str(matches[-1]).strip()
    stripped = str(text or "").strip()
    try:
        value = json.loads(stripped)
    except json.JSONDecodeError:
        value = None
    if isinstance(value, dict):
        for key in ("code", "python", "step_code", "final_script"):
            if isinstance(value.get(key), str) and value[key].strip():
                return value[key].strip()
    return stripped


def _mapping_accesses(tree: ast.AST, mapping_name: str) -> set[str]:
    accesses: set[str] = set()
    for item in ast.walk(tree):
        if isinstance(item, ast.Subscript) and isinstance(item.value, ast.Name) and item.value.id == mapping_name:
            slice_value = item.slice
            if isinstance(slice_value, ast.Constant) and isinstance(slice_value.value, str):
                accesses.add(slice_value.value)
        if not isinstance(item, ast.Call) or not isinstance(item.func, ast.Attribute):
            continue
        if not (isinstance(item.func.value, ast.Name) and item.func.value.id == mapping_name):
            continue
        if item.func.attr != "get" or not item.args:
            continue
        if isinstance(item.args[0], ast.Constant) and isinstance(item.args[0].value, str):
            accesses.add(item.args[0].value)
    return accesses


def _input_accesses(tree: ast.AST) -> set[str]:
    return _mapping_accesses(tree, "inputs")


def validate_step_code(
    code: str,
    *,
    required_input_ids: list[str] | None = None,
    allowed_input_ids: list[str] | None = None,
    allowed_dependency_ids: list[str] | None = None,
    original_value_required: bool = False,
    source_text: str = "",
) -> list[str]:
    issues: list[str] = []
    try:
        tree = ast.parse(code)
    except SyntaxError as exc:
        return [f"syntax_error:{exc.msg}:line_{exc.lineno}"]
    apply_functions = [
        item for item in tree.body if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name == "apply_step"
    ]
    if len(apply_functions) != 1:
        issues.append("exactly_one_apply_step_function_required")
    for item in tree.body:
        if isinstance(item, (ast.Import, ast.ImportFrom)):
            names = [alias.name for alias in item.names] if isinstance(item, ast.Import) else [str(item.module or "")]
            for name in names:
                root = name.split(".", 1)[0]
                if root not in _ALLOWED_IMPORT_ROOTS:
                    issues.append(f"forbidden_import:{root}")
        elif isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name == "apply_step":
            continue
        elif isinstance(item, ast.Expr) and isinstance(item.value, ast.Constant) and isinstance(item.value.value, str):
            continue
        else:
            issues.append(f"forbidden_top_level_statement:{type(item).__name__}")
    if apply_functions:
        function = apply_functions[0]
        if isinstance(function, ast.AsyncFunctionDef):
            issues.append("apply_step_must_be_synchronous")
        arg_names = [item.arg for item in function.args.args]
        if arg_names[:3] != ["state", "inputs", "deps"] or len(arg_names) != 3:
            issues.append("apply_step_signature_must_be_state_inputs_deps")
    for item in ast.walk(tree):
        if isinstance(item, ast.Call):
            if isinstance(item.func, ast.Name) and item.func.id in _FORBIDDEN_CALL_NAMES:
                issues.append(f"forbidden_call:{item.func.id}")
            if isinstance(item.func, ast.Attribute) and item.func.attr in _FORBIDDEN_ATTRS:
                issues.append(f"forbidden_io_call:{item.func.attr}")
        if isinstance(item, (ast.Import, ast.ImportFrom)):
            names = [alias.name for alias in item.names] if isinstance(item, ast.Import) else [str(item.module or "")]
            for name in names:
                root = name.split(".", 1)[0]
                if root not in _ALLOWED_IMPORT_ROOTS:
                    issues.append(f"forbidden_import:{root}")
    accesses = _input_accesses(tree)
    if allowed_input_ids is not None:
        allowed_inputs = set(allowed_input_ids)
        for input_id in sorted(accesses - allowed_inputs):
            issues.append(f"undeclared_raw_input_access:{input_id}")
    dependency_accesses = _mapping_accesses(tree, "deps")
    if allowed_dependency_ids is not None:
        allowed_dependencies = set(allowed_dependency_ids)
        for dependency_id in sorted(dependency_accesses - allowed_dependencies):
            issues.append(f"undeclared_dependency_access:{dependency_id}")
    for input_id in required_input_ids or []:
        if input_id not in accesses:
            issues.append(f"declared_side_input_not_consumed:{input_id}")
    if original_value_required and not accesses:
        issues.append("original_value_rule_must_access_raw_inputs")
    if _strict_mapping_replacement(source_text):
        compact_code = re.sub(r"\s+", " ", code)
        restores_original = bool(
            re.search(r"\.map\s*\([^)]*\)\s*\.fillna\s*\(", compact_code, re.IGNORECASE)
            or re.search(
                r"\.where\s*\([^,]+,\s*(?:state|df|result|merged)\s*\[",
                compact_code,
                re.IGNORECASE,
            )
            or re.search(r"\.combine_first\s*\(", compact_code, re.IGNORECASE)
        )
        if restores_original:
            issues.append("strict_mapping_replacement_restores_unmatched_source_values")
    return sorted(set(issues))


def _strict_mapping_replacement(source_text: str) -> bool:
    text = str(source_text or "")
    if not re.search(r"\b(?:map|mapping|convert|standard(?:ize|ization)?|unify)\b", text, re.IGNORECASE):
        return False
    if not re.search(r"\b(?:standard|codes?|terminology)\b", text, re.IGNORECASE):
        return False
    return re.search(
        r"\b(?:keep|retain|preserve|leave)\s+(?:all\s+)?(?:other|unmatched|unknown|original)",
        text,
        re.IGNORECASE,
    ) is None


def _compact_table_profile(profile: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(profile, dict):
        return {}
    result = {
        key: profile.get(key)
        for key in ("shape", "columns", "dtypes", "head", "null_counts", "blank_counts", "unique_counts")
        if profile.get(key) not in (None, {}, [])
    }
    column_profiles = []
    for item in profile.get("column_profiles") or []:
        if not isinstance(item, dict):
            continue
        column_profiles.append(
            {
                key: item.get(key)
                for key in (
                    "name",
                    "physical_dtype",
                    "distinct_count",
                    "uniqueness_ratio",
                    "duplicate_factor",
                    "key_likelihood",
                    "numeric_summary",
                    "top_values",
                )
                if item.get(key) not in (None, {}, [])
            }
        )
    if column_profiles:
        result["column_profiles"] = column_profiles
    return result


def _input_profiles(
    *,
    workspace_manifest: list[dict[str, Any]],
    data_profiling: dict[str, Any],
) -> dict[str, dict[str, Any]]:
    profiles = [item for item in data_profiling.get("inputs") or [] if isinstance(item, dict)]
    result: dict[str, dict[str, Any]] = {}
    for index, manifest in enumerate(workspace_manifest, start=1):
        input_id = f"input{int(manifest.get('input_index') or index)}"
        workspace_path = str(Path(str(manifest.get("workspace_path") or "")).resolve())
        matched = next(
            (
                profile
                for profile in profiles
                if str(Path(str(profile.get("path") or "")).resolve()) == workspace_path
            ),
            profiles[index - 1] if index <= len(profiles) else {},
        )
        result[input_id] = _compact_table_profile(matched)
    return result


def _step_prompt(
    *,
    step: IncrementalStepSpec,
    input_profiles: dict[str, dict[str, Any]],
    dependency_profiles: dict[str, dict[str, Any]],
    feedback: dict[str, Any] | None,
    previous_code: str,
) -> tuple[str, str]:
    system = (
        "You are a compiler backend for one public tabular physical stage. Return only Python source code. "
        "Define exactly `def apply_step(state, inputs, deps):` and return one pandas DataFrame. "
        "The module may contain imports and that one function only. Do not read or write files, use network, "
        "spawn processes, inspect environment variables, or infer evaluator/gold values. Copy state before mutation. "
        "Implement every supplied source rule exactly once and in the listed order. Preserve row order, row grain, nulls, and unrelated columns "
        "unless the rule explicitly changes them. Resolve column names and join keys only from supplied public profiles. "
        "For mappings and joins, assert key uniqueness or use a map/validated merge when row preservation is required. "
        "A mapping side table is lookup-only: do not retain its key, value, description, or helper columns unless the "
        "public rule explicitly requests those columns in the result. "
        "For pivots, keep row/index columns first and order dynamic value columns lexicographically unless the public "
        "rule supplies a different column order. "
        "`state` is the authoritative latest version selected by the public lineage contract. Do not reload its raw "
        "source from `inputs` unless the contract explicitly lists that raw input for original-value access. `inputs` "
        "contains raw tables keyed as input1, input2, etc.; `deps` contains prior rule results. Consume required raw "
        "side inputs from `inputs` and prior-result side inputs from `deps`. When a rule names original/raw values, "
        "read them from the aligned raw input while applying the operation to `state`."
    )
    schema_contract = step.optimizer_node.get("schema_contract") if isinstance(step.optimizer_node, dict) else {}
    physical_plan = step.optimizer_node.get("physical_plan") if isinstance(step.optimizer_node, dict) else {}
    overlap = (schema_contract or {}).get("overlap_resolution_contract")
    if not isinstance(overlap, dict):
        overlap = (physical_plan or {}).get("overlap_resolution_contract")
    collision_policy = str((schema_contract or {}).get("column_collision_policy") or "")
    preserve_both = collision_policy == "preserve_both_with_deterministic_suffixes"
    canonical_bindings = []
    for binding in (overlap or {}).get("bindings") or []:
        if preserve_both:
            break
        if not isinstance(binding, dict) or not isinstance(binding.get("recommended_canonical_source"), dict):
            continue
        if not str(binding.get("selection_basis") or "").casefold().startswith("explicit public replacement"):
            continue
        canonical_bindings.append(
            {
                "semantic_column": binding.get("semantic_column"),
                "required_source": binding.get("recommended_canonical_source"),
                "prohibit_silent_side_bias": True,
            }
        )
    mandatory_contracts = {
        "state_id": step.state_id,
        "required_raw_side_inputs": [item for item in step.input_ids if item != step.state_id],
        "expected_schema_after": (schema_contract or {}).get("ordered_schema_after") or [],
        "join_key_contract": (schema_contract or {}).get("join_key_contract") or {},
        "canonical_overlap_bindings": canonical_bindings,
        "detail_branch_required": (schema_contract or {}).get("detail_branch_required") or {},
        "detail_branch_inputs_required": (schema_contract or {}).get("detail_branch_inputs_required") or [],
        "representative_columns_required": (schema_contract or {}).get("representative_columns_required") or {},
        "pivot_contract": (schema_contract or {}).get("pivot_contract") or {},
        "mapping_unmatched_policy": (
            "strict_replacement_unmatched_becomes_missing"
            if _strict_mapping_replacement(step.source_text)
            else "preserve_only_when_public_rule_requests_it"
        ),
    }
    compact_ir = {
        key: step.ir_node.get(key)
        for key in (
            "primary_operation",
            "parameters",
            "columns_read",
            "columns_created",
            "columns_removed",
            "rowset_semantics",
            "grain_after",
            "cardinality_expectation",
            "null_policy",
        )
        if step.ir_node.get(key) not in (None, "", [], {})
    }
    compact_optimizer = {
        "logical_operator": step.optimizer_node.get("logical_operator"),
        "selected_public_binding": step.optimizer_node.get("selected_public_binding"),
        "physical_plan": {
            key: (physical_plan or {}).get(key)
            for key in (
                "implementation",
                "status",
                "join_type",
                "left_input",
                "right_input",
                "left_key",
                "right_key",
                "validate",
                "engine",
                "required_checks",
            )
            if (physical_plan or {}).get(key) not in (None, "", [], {})
        },
        "downstream_required_columns": step.optimizer_node.get("downstream_required_columns") or [],
    }
    payload: dict[str, Any] = {
        "step_contract": {
            "node_id": step.node_id,
            "source_rule": step.source_rule,
            "source_text": step.source_text,
            "state_id": step.state_id,
            "dependencies": step.dependencies,
            "lineage_binding": step.binding_metadata,
            "operations": step.operations,
            "barrier": step.barrier,
        },
        "mandatory_contracts": mandatory_contracts,
        "typed_ir_node": compact_ir,
        "optimizer_node": compact_optimizer,
        "state_profile": dependency_profiles.get(step.state_id) or input_profiles.get(step.state_id) or {},
        "dependency_profiles": {
            key: dependency_profiles[key]
            for key in step.dependencies
            if key in dependency_profiles
        },
        "prior_result_catalog": {
            key: {
                "row_count": value.get("row_count"),
                "columns": value.get("columns"),
                "dtypes": value.get("dtypes"),
            }
            for key, value in dependency_profiles.items()
            if key in step.dependencies
        },
        "input_profiles": {
            key: input_profiles[key]
            for key in step.dependencies
            if key in input_profiles
        },
        "raw_input_catalog": {
            key: {
                "shape": value.get("shape"),
                "columns": value.get("columns"),
                "dtypes": value.get("dtypes"),
            }
            for key, value in input_profiles.items()
            if key in step.input_ids
        },
    }
    if requires_original_value_access(step.source_text):
        payload["raw_lineage_profiles"] = {
            key: value for key, value in input_profiles.items() if key in step.input_ids
        }
    if feedback:
        payload["repair_feedback"] = feedback
        payload["previous_code"] = previous_code
    return system, json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)


def _read_manifest_frame(workspace_manifest: list[dict[str, Any]], input_id: str) -> pd.DataFrame | None:
    for index, item in enumerate(workspace_manifest, start=1):
        candidate = f"input{int(item.get('input_index') or index)}"
        if candidate != input_id:
            continue
        path = Path(str(item.get("workspace_path") or ""))
        suffix = path.suffix.casefold()
        if suffix == ".csv":
            return pd.read_csv(path)
        if suffix in {".tsv", ".txt"}:
            return pd.read_csv(path, sep="\t")
        if suffix in {".parquet", ".pq"}:
            return pd.read_parquet(path)
        if suffix in {".json", ".jsonl"}:
            return pd.read_json(path, lines=suffix == ".jsonl")
    return None


def _values_equal(left: pd.Series, right: pd.Series) -> pd.Series:
    left_numeric = pd.to_numeric(left, errors="coerce")
    right_numeric = pd.to_numeric(right, errors="coerce")
    numeric = left_numeric.notna() & right_numeric.notna()
    equal = left.astype("string").fillna("<NA>") == right.astype("string").fillna("<NA>")
    if numeric.any():
        equal.loc[numeric] = (left_numeric.loc[numeric] - right_numeric.loc[numeric]).abs() <= 1e-9
    return equal


def _canonical_overlap_issues(
    *,
    step: IncrementalStepSpec,
    checkpoint_path: Path,
    workspace_manifest: list[dict[str, Any]],
) -> list[str]:
    schema_contract = step.optimizer_node.get("schema_contract") if isinstance(step.optimizer_node, dict) else {}
    physical_plan = step.optimizer_node.get("physical_plan") if isinstance(step.optimizer_node, dict) else {}
    contract = (schema_contract or {}).get("overlap_resolution_contract")
    if not isinstance(contract, dict):
        contract = (physical_plan or {}).get("overlap_resolution_contract")
    if str((schema_contract or {}).get("column_collision_policy") or "") == "preserve_both_with_deterministic_suffixes":
        return []
    bindings = (contract or {}).get("bindings") or []
    if not bindings or not checkpoint_path.exists():
        return []
    try:
        output = pd.read_pickle(checkpoint_path)
    except Exception:
        return []
    issues: list[str] = []
    output_by_name = {str(column).casefold(): str(column) for column in output.columns}
    for binding in bindings:
        if not isinstance(binding, dict):
            continue
        if not str(binding.get("selection_basis") or "").casefold().startswith("explicit public replacement"):
            continue
        semantic_name = str(binding.get("semantic_column") or "")
        recommended = binding.get("recommended_canonical_source")
        if not semantic_name or not isinstance(recommended, dict):
            continue
        source_id = str(recommended.get("input") or "")
        source_name = str(recommended.get("column") or semantic_name)
        output_name = output_by_name.get(semantic_name.casefold())
        source = _read_manifest_frame(workspace_manifest, source_id)
        if output_name is None or source is None or source_name not in source.columns:
            continue
        physical_left_input = str((physical_plan or {}).get("left_input") or "")
        physical_right_input = str((physical_plan or {}).get("right_input") or "")
        physical_source_key = ""
        physical_output_key = ""
        if source_id == physical_left_input:
            physical_source_key = str((physical_plan or {}).get("left_key") or "")
            physical_output_key = physical_source_key
        elif source_id == physical_right_input:
            physical_source_key = str((physical_plan or {}).get("right_key") or "")
            physical_output_key = str((physical_plan or {}).get("left_key") or physical_source_key)
        # A canonical binding for the join key itself is tautological after a
        # successful equi-join. Validate payload overlaps using that key, but
        # do not try to validate the key through a weaker alternate key.
        if semantic_name.casefold() == physical_output_key.casefold() and physical_output_key:
            continue
        common = [
            str(column)
            for column in source.columns
            if str(column) in output.columns and str(column).casefold() not in {source_name.casefold(), semantic_name.casefold()}
        ]
        ranked: list[tuple[int, float, str, str]] = []
        if (
            physical_source_key in source.columns
            and physical_output_key in output.columns
            and physical_source_key.casefold() != source_name.casefold()
        ):
            ranked.append((10, 1.0, physical_output_key, physical_source_key))
        for key in common:
            non_null = source[key].dropna()
            if non_null.empty or float(non_null.nunique(dropna=True)) / float(len(non_null)) < 0.95:
                continue
            overlap = int(output[key].isin(set(non_null.tolist())).sum())
            if overlap:
                key_bonus = 2 if re.search(r"(?:^id$|_id$|id_|normalized)", key, re.IGNORECASE) else 0
                ranked.append((key_bonus, overlap / max(1, len(output)), key, key))
        if not ranked:
            continue
        _, _, output_key, source_key = max(ranked)
        canonical = source.dropna(subset=[source_key]).drop_duplicates(source_key, keep="first").set_index(source_key)[source_name]
        expected = output[output_key].map(canonical)
        comparable = expected.notna() & output[output_name].notna()
        if int(comparable.sum()) < 3:
            continue
        mismatch_count = int((~_values_equal(output.loc[comparable, output_name], expected.loc[comparable])).sum())
        if mismatch_count:
            issues.append(
                f"canonical_overlap_binding_mismatch:{semantic_name}:required_source={source_id}.{source_name}:"
                f"key={output_key}:mismatches={mismatch_count}"
            )
    return issues


def _validate_execution(
    step: IncrementalStepSpec,
    report: dict[str, Any],
    *,
    checkpoint_path: Path,
    workspace_manifest: list[dict[str, Any]],
) -> list[str]:
    if report.get("ok") is not True:
        return [f"execution_error:{report.get('error_type')}:{report.get('error')}"]
    before = report.get("state_profile") if isinstance(report.get("state_profile"), dict) else {}
    after = report.get("output_profile") if isinstance(report.get("output_profile"), dict) else {}
    issues: list[str] = []
    before_rows = int(before.get("row_count") or 0)
    after_rows = int(after.get("row_count") or 0)
    rowset = str(step.ir_node.get("rowset_semantics") or "")
    cardinality = str(step.ir_node.get("cardinality_expectation") or "")
    if before.get("present"):
        if rowset == "row_preserving" or cardinality == "equal":
            if after_rows != before_rows:
                issues.append(f"row_count_must_equal_state:{before_rows}!={after_rows}")
        elif rowset in {"row_reducing", "filtering"} and after_rows > before_rows:
            issues.append(f"row_reducing_step_expanded_rows:{before_rows}->{after_rows}")
        elif rowset in {"row_expanding", "append"} and after_rows < before_rows:
            issues.append(f"row_expanding_step_reduced_rows:{before_rows}->{after_rows}")
    after_columns = [str(item) for item in after.get("columns") or []]
    if len(after_columns) != len(set(after_columns)):
        issues.append("duplicate_output_columns")
    if "join" in set(step.operations) and before_rows > 0 and after_rows > 0:
        before_columns = {str(item) for item in before.get("columns") or []}
        added_payload = [item for item in after_columns if item not in before_columns]
        null_counts = after.get("null_counts") if isinstance(after.get("null_counts"), dict) else {}
        if added_payload and all(int(null_counts.get(item) or 0) == after_rows for item in added_payload):
            issues.append(f"join_payload_all_null:{added_payload}")
    for column in step.ir_node.get("columns_created") or []:
        if str(column) not in after_columns:
            issues.append(f"missing_created_column:{column}")
        elif after_rows > 0 and int((after.get("null_counts") or {}).get(str(column)) or 0) == after_rows:
            issues.append(f"created_column_all_null:{column}")
    for column in step.ir_node.get("columns_removed") or []:
        if str(column) in after_columns:
            issues.append(f"column_not_removed:{column}")
    preservation_operations = {"filter", "sort", "format", "map_values", "fill_missing", "derive", "transform", "reorder_rows"}
    if (
        set(step.operations).issubset(preservation_operations)
        and "project" not in set(step.operations)
        and "split" not in set(step.operations)
    ):
        before_columns = [str(item) for item in before.get("columns") or []]
        explicitly_removed = {str(item).casefold() for item in step.ir_node.get("columns_removed") or []}
        unexpectedly_missing = [
            item for item in before_columns
            if item.casefold() not in explicitly_removed and item not in after_columns
        ]
        if unexpectedly_missing:
            issues.append(f"row_level_operation_dropped_columns:{unexpectedly_missing}")
    if "map_values" in set(step.operations):
        before_columns = [str(item) for item in before.get("columns") or []]
        explicitly_created = {str(item).casefold() for item in step.ir_node.get("columns_created") or []}
        unexpectedly_added = [
            item
            for item in after_columns
            if item not in before_columns and item.casefold() not in explicitly_created
        ]
        if unexpectedly_added:
            issues.append(f"mapping_side_table_columns_leaked:{unexpectedly_added}")
    schema_contract = step.optimizer_node.get("schema_contract") if isinstance(step.optimizer_node, dict) else {}
    expected = [str(item) for item in (schema_contract or {}).get("ordered_schema_after") or []]
    if str((schema_contract or {}).get("schema_status") or "") == "resolved" and expected:
        missing = [item for item in expected if item not in after_columns]
        if missing:
            issues.append(f"optimizer_expected_columns_missing:{missing}")
        if "project" in set(step.operations) and after_columns != expected:
            issues.append(f"projection_order_mismatch:expected={expected}:actual={after_columns}")
    if before_rows > 0 and after_rows == 0 and rowset == "row_preserving":
        issues.append("row_preserving_step_returned_empty_table")
    pivot_contract = (schema_contract or {}).get("pivot_contract") if isinstance(schema_contract, dict) else {}
    if step.primary_operation == "pivot" and isinstance(pivot_contract, dict):
        row_index = str(pivot_contract.get("row_index") or "")
        index_names = [str(item) for item in after.get("index_names") or []]
        if row_index and row_index not in index_names and row_index not in after_columns:
            issues.append(f"pivot_row_dimension_missing_from_index_and_columns:{row_index}")
        if before_rows > 0 and int(after.get("column_count") or len(after_columns)) == 0:
            issues.append("pivot_output_missing_value_columns")
    null_change_allowed = re.search(
        r"\b(?:null|missing|empty|blank|invalid|unmatched)\b",
        step.source_text,
        re.IGNORECASE,
    ) is not None or _strict_mapping_replacement(step.source_text)
    if not null_change_allowed and not set(step.operations).intersection({"join", "append", "aggregate", "pivot"}):
        before_nulls = before.get("null_counts") if isinstance(before.get("null_counts"), dict) else {}
        after_nulls = after.get("null_counts") if isinstance(after.get("null_counts"), dict) else {}
        named_columns = {str(item) for item in step.ir_node.get("columns_read") or []}
        for column in sorted(set(before_nulls).intersection(after_nulls)):
            if named_columns and column not in named_columns:
                continue
            if int(after_nulls.get(column) or 0) > int(before_nulls.get(column) or 0):
                issues.append(
                    f"unexpected_new_nulls:{column}:{before_nulls.get(column, 0)}->{after_nulls.get(column, 0)}"
                )
    issues.extend(
        _canonical_overlap_issues(
            step=step,
            checkpoint_path=checkpoint_path,
            workspace_manifest=workspace_manifest,
        )
    )
    return issues


def _build_step_worker_payload(
    *,
    step: IncrementalStepSpec,
    code_path: Path,
    checkpoint_path: Path,
    report_path: Path,
    workspace_manifest: list[dict[str, Any]],
    dependency_checkpoints: dict[str, Path],
) -> dict[str, Any]:
    # LATENCY OPTIMIZATION: load only direct DAG dependencies. This also makes
    # undeclared input access visible instead of masking it with global state.
    required_inputs = set(step.input_ids)
    if step.state_id.startswith("input"):
        required_inputs.add(step.state_id)
    inputs: dict[str, str] = {}
    for index, item in enumerate(workspace_manifest, start=1):
        input_id = f"input{int(item.get('input_index') or index)}"
        if input_id in required_inputs:
            inputs[input_id] = str(item.get("workspace_path") or "")
    required_dependencies = {
        item for item in step.dependencies if not item.startswith("input")
    }
    if step.state_id and not step.state_id.startswith("input"):
        required_dependencies.add(step.state_id)
    return {
        "node_id": step.node_id,
        "state_id": step.state_id,
        "code_path": str(code_path),
        "output_path": str(checkpoint_path),
        "report_path": str(report_path),
        "inputs": inputs,
        "deps": {
            key: str(dependency_checkpoints[key])
            for key in sorted(required_dependencies)
            if key in dependency_checkpoints
        },
    }


def _run_step_worker(
    *,
    step: IncrementalStepSpec,
    code_path: Path,
    checkpoint_path: Path,
    report_path: Path,
    spec_path: Path,
    workspace_manifest: list[dict[str, Any]],
    dependency_checkpoints: dict[str, Path],
    timeout_sec: int,
) -> dict[str, Any]:
    payload = _build_step_worker_payload(
        step=step,
        code_path=code_path,
        checkpoint_path=checkpoint_path,
        report_path=report_path,
        workspace_manifest=workspace_manifest,
        dependency_checkpoints=dependency_checkpoints,
    )
    spec_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    command = [
        sys.executable,
        "-m",
        "tableflow.processing.runtime.incremental_step_worker",
        "--spec",
        str(spec_path),
    ]
    try:
        completed = subprocess.run(
            command,
            cwd=str(Path(__file__).resolve().parents[3]),
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            timeout=max(5, timeout_sec),
            env={**os.environ, "PYTHONHASHSEED": "0", "PYTHONUTF8": "1"},
        )
    except subprocess.TimeoutExpired as exc:
        return {
            "schema_version": "dataflow.sdk_incremental_step_execution.v1",
            "node_id": step.node_id,
            "ok": False,
            "error_type": "TimeoutExpired",
            "error": f"incremental step timed out after {timeout_sec}s",
            "stdout": str(exc.stdout or "")[-4000:],
            "stderr": str(exc.stderr or "")[-4000:],
        }
    if report_path.exists():
        try:
            report = json.loads(report_path.read_text(encoding="utf-8"))
        except Exception as exc:
            report = {"ok": False, "error_type": type(exc).__name__, "error": str(exc)}
    else:
        report = {
            "ok": False,
            "error_type": "MissingStepReport",
            "error": f"worker exited {completed.returncode} without report",
        }
    report["returncode"] = completed.returncode
    report["stdout"] = completed.stdout[-4000:]
    report["stderr"] = completed.stderr[-4000:]
    return report


class _ApplyStepRenamer(ast.NodeTransformer):
    def __init__(self, replacement: str):
        self.replacement = replacement

    def visit_FunctionDef(self, node: ast.FunctionDef) -> Any:
        if node.name == "apply_step":
            node.name = self.replacement
        return self.generic_visit(node)


def _renamed_step_code(code: str, function_name: str) -> str:
    tree = ast.parse(code)
    tree = _ApplyStepRenamer(function_name).visit(tree)
    ast.fix_missing_locations(tree)
    return ast.unparse(tree)


def compose_final_script(
    *,
    steps: list[IncrementalStepSpec],
    code_by_node: dict[str, str],
    workspace_manifest: list[dict[str, Any]],
    output_contract: dict[str, Any] | None = None,
) -> str:
    sections = [
        "from __future__ import annotations",
        "import argparse",
        "from pathlib import Path",
        "import pandas as pd",
    ]
    function_names: dict[str, str] = {}
    for index, step in enumerate(steps, start=1):
        function_name = f"apply_step_{index}"
        function_names[step.node_id] = function_name
        sections.append(
            f"# Rule {step.index}: incremental node {step.node_id}\n"
            + _renamed_step_code(code_by_node[step.node_id], function_name)
        )
    manifest_rows = [
        {
            "input_id": f"input{int(item.get('input_index') or index)}",
            "local_name": str(item.get("local_name") or Path(str(item.get("workspace_path") or "")).name),
        }
        for index, item in enumerate(workspace_manifest, start=1)
    ]
    driver = [
        f"INPUT_MANIFEST = {manifest_rows!r}",
        "",
        "def _resolve_input(values, local_name, index):",
        "    supplied = [Path(value) for value in values]",
        "    roots = [path for path in supplied if path.is_dir()]",
        "    files = [path for path in supplied if path.is_file()]",
        "    candidates = [root / local_name for root in roots]",
        "    candidates.extend(path for path in files if path.name == local_name)",
        "    path = next((candidate for candidate in candidates if candidate.exists()), None)",
        "    if path is None and index < len(files):",
        "        path = files[index]",
        "    if path is None:",
        "        raise FileNotFoundError(local_name)",
        "    return path",
        "",
        "def main():",
        "    parser = argparse.ArgumentParser()",
        "    parser.add_argument('--input', nargs='+', required=True)",
        "    parser.add_argument('--output_path_dir', required=True)",
        "    args = parser.parse_args()",
        "    inputs = {}",
    ]
    for index, item in enumerate(workspace_manifest):
        input_id = f"input{int(item.get('input_index') or index + 1)}"
        local_name = str(item.get("local_name") or Path(str(item.get("workspace_path") or "")).name)
        suffix = str(item.get("suffix") or Path(local_name).suffix).casefold()
        path_expression = f"_resolve_input(args.input, {local_name!r}, {index})"
        if suffix == ".csv":
            read_expression = f"pd.read_csv({path_expression})"
        elif suffix in {".tsv", ".txt"}:
            read_expression = f"pd.read_csv({path_expression}, sep='\\t')"
        elif suffix in {".parquet", ".pq"}:
            read_expression = f"pd.read_parquet({path_expression})"
        elif suffix in {".json", ".jsonl"}:
            read_expression = f"pd.read_json({path_expression}, lines={suffix == '.jsonl'!r})"
        else:
            raise ValueError(f"unsupported incremental input format: {local_name}")
        driver.append(f"    inputs[{input_id!r}] = {read_expression}")
    driver.extend(
        [
        "    deps = {}",
        ]
    )
    for step in steps:
        state_expr = f"deps.get({step.state_id!r}, inputs.get({step.state_id!r}))" if step.state_id else "None"
        step_input_ids = [item for item in step.input_ids if item.startswith("input")]
        step_dependency_ids = [item for item in step.dependencies if not item.startswith("input")]
        driver.extend(
            [
                f"    state = {state_expr}",
                f"    deps[{step.node_id!r}] = {function_names[step.node_id]}(",
                "        state.copy(deep=True) if isinstance(state, pd.DataFrame) else None,",
                f"        {{key: inputs[key].copy(deep=True) for key in {step_input_ids!r}}},",
                f"        {{key: deps[key].copy(deep=True) for key in {step_dependency_ids!r}}},",
                "    )",
                f"    if not isinstance(deps[{step.node_id!r}], pd.DataFrame):",
                f"        raise TypeError({step.node_id!r} + ' did not return a DataFrame')",
            ]
        )
    final_node = steps[-1].node_id
    contract = output_contract if isinstance(output_contract, dict) else {}
    output_name = str(contract.get("artifact") or "gt.csv")
    ordered_columns = [str(item) for item in contract.get("ordered_columns") or []]
    driver.extend(
        [
            "    output_dir = Path(args.output_path_dir)",
            "    output_dir.mkdir(parents=True, exist_ok=True)",
            f"    final_frame = deps[{final_node!r}]",
        ]
    )
    if ordered_columns:
        driver.extend(
            [
                f"    ordered_columns = {ordered_columns!r}",
                "    missing_columns = [column for column in ordered_columns if column not in final_frame.columns]",
                "    if missing_columns:",
                "        raise KeyError(f'Public output columns missing: {missing_columns}')",
                "    final_frame = final_frame.loc[:, ordered_columns]",
            ]
        )
    driver.extend(
        [
            f"    final_frame.to_csv(output_dir / {output_name!r}, index=False)",
            "",
            "if __name__ == '__main__':",
            "    main()",
        ]
    )
    sections.append("\n".join(driver))
    return "\n\n".join(sections) + "\n"


def _merge_usage(total: dict[str, Any], incoming: dict[str, Any]) -> None:
    for key, value in (incoming or {}).items():
        if isinstance(value, (int, float)):
            total[key] = total.get(key, 0) + value


async def run_incremental_pipeline(
    *,
    run_dir: Path,
    task_objective: str,
    workspace_manifest: list[dict[str, Any]],
    data_profiling: dict[str, Any],
    tabular_ir: dict[str, Any],
    optimizer_plan: dict[str, Any],
    primary_model: str,
    fast_model: str,
    base_url: str,
    api_key: str,
    mode: str | None = None,
    enable_fusion: bool | None = None,
    max_fused_nodes: int | None = None,
) -> IncrementalPipelineResult:
    started = time.perf_counter()
    route = decide_incremental_route(tabular_ir=tabular_ir, model=primary_model, mode=mode)
    # Keep physical components short. The plan/report payloads retain node
    # identifiers and attempt semantics, while bounded paths prevent Windows
    # post-generation failures under descriptive service run roots.
    root = run_dir / "i"
    root.mkdir(parents=True, exist_ok=True)
    if not route.enabled:
        report = {
            "schema_version": "dataflow.sdk_incremental_pipeline.v1",
            "success": False,
            "route": asdict(route),
            "fallback_recommended": True,
            "steps": [],
        }
        (root / "r.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        return IncrementalPipelineResult(False, None, report)
    try:
        logical_steps = build_incremental_plan(
            tabular_ir=tabular_ir,
            optimizer_plan=optimizer_plan,
            primary_model=primary_model,
            fast_model=fast_model,
        )
        fusion_enabled = (
            _env_flag("DF_PROCESSING_SDK_INCREMENTAL_FUSION", True)
            if enable_fusion is None
            else bool(enable_fusion)
        )
        resolved_max_fused_nodes = max(
            1,
            max_fused_nodes
            if max_fused_nodes is not None
            else _env_int("DF_PROCESSING_SDK_INCREMENTAL_MAX_FUSED_NODES", 3),
        )
        steps = optimize_incremental_steps(
            logical_steps,
            enabled=fusion_enabled,
            max_fused_nodes=resolved_max_fused_nodes,
        )
    except Exception as exc:
        report = {
            "schema_version": "dataflow.sdk_incremental_pipeline.v1",
            "success": False,
            "route": asdict(route),
            "error": f"plan_error:{type(exc).__name__}:{exc}",
            "fallback_recommended": True,
            "steps": [],
        }
        (root / "r.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        return IncrementalPipelineResult(False, None, report)
    (root / "p.json").write_text(
        json.dumps(
            {
                "schema_version": "dataflow.sdk_incremental_physical_plan.v1",
                "fusion_enabled": fusion_enabled,
                "max_fused_nodes": resolved_max_fused_nodes,
                "logical_node_count": len(logical_steps),
                "physical_stage_count": len(steps),
                "logical_steps": [asdict(step) for step in logical_steps],
                "physical_stages": [asdict(step) for step in steps],
            },
            ensure_ascii=False,
            indent=2,
            default=str,
        ),
        encoding="utf-8",
    )
    optimization_summary = {
        "fusion_enabled": fusion_enabled,
        "configured_max_fused_nodes": resolved_max_fused_nodes,
        "max_physical_width": max((len(step.logical_node_ids) for step in steps), default=0),
        "logical_node_count": len(logical_steps),
        "physical_stage_count": len(steps),
        "fused_stage_count": sum(1 for step in steps if len(step.logical_node_ids) > 1),
        "fused_logical_node_count": sum(
            len(step.logical_node_ids)
            for step in steps
            if len(step.logical_node_ids) > 1
        ),
    }
    public_input_profiles = _input_profiles(
        workspace_manifest=workspace_manifest,
        data_profiling=data_profiling,
    )
    dependency_profiles: dict[str, dict[str, Any]] = {}
    dependency_checkpoints: dict[str, Path] = {}
    code_by_node: dict[str, str] = {}
    step_reports: list[dict[str, Any]] = []
    transcript: list[dict[str, Any]] = []
    usage: dict[str, Any] = {}
    max_repairs = max(0, _env_int("DF_PROCESSING_SDK_INCREMENTAL_STEP_REPAIRS", 2))
    provider_timeout = max(10, _env_int("DF_PROCESSING_SDK_INCREMENTAL_PROVIDER_TIMEOUT_SEC", 120))
    worker_timeout = max(10, _env_int("DF_PROCESSING_SDK_INCREMENTAL_STEP_TIMEOUT_SEC", 90))
    for step in steps:
        step_dir = root / f"s{step.index:02d}"
        step_dir.mkdir(parents=True, exist_ok=True)
        attempts: list[dict[str, Any]] = []
        feedback: dict[str, Any] | None = None
        previous_code = ""
        step_succeeded = False
        for attempt_index in range(1, max_repairs + 2):
            attempt_model = step.model if attempt_index == 1 else primary_model
            deterministic_lowering = deterministic_step_code(step) if attempt_index == 1 else None
            if deterministic_lowering is not None:
                deterministic_code, lowering_reason = deterministic_lowering
                system_prompt = "deterministic physical lowering; no provider prompt"
                user_prompt = json.dumps(
                    {"node_id": step.node_id, "lowering_reason": lowering_reason},
                    ensure_ascii=False,
                )
            else:
                deterministic_code = ""
                lowering_reason = ""
                system_prompt, user_prompt = _step_prompt(
                    step=step,
                    input_profiles=public_input_profiles,
                    dependency_profiles=dependency_profiles,
                    feedback=feedback,
                    previous_code=previous_code,
                )
            prompt_path = step_dir / f"a{attempt_index}.prompt.json"
            prompt_path.write_text(
                json.dumps({"system": system_prompt, "user": user_prompt}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            attempt_started = time.perf_counter()
            try:
                if deterministic_lowering is not None:
                    response_text = deterministic_code
                    provider_report = {
                        "model": "deterministic",
                        "transport": "deterministic_physical_lowering",
                        "duration_ms": 0,
                        "usage": {},
                        "reason": lowering_reason,
                    }
                else:
                    response = await asyncio.to_thread(
                        call_openai_compatible_response,
                        base_url=base_url,
                        api_key=api_key,
                        model=attempt_model,
                        system_prompt=system_prompt,
                        user_prompt=user_prompt,
                        timeout_sec=provider_timeout,
                        max_tokens=max(800, _env_int("DF_PROCESSING_SDK_INCREMENTAL_MAX_TOKENS", 2600)),
                        retries=max(0, _env_int("DF_PROCESSING_SDK_INCREMENTAL_PROVIDER_RETRIES", 3)),
                        retry_delay_sec=1.0,
                        temperature=0.0,
                    )
                    _merge_usage(usage, response.usage)
                    response_text = response.text
                    provider_report = {
                        "model": response.model,
                        "transport": response.transport,
                        "duration_ms": response.duration_ms,
                        "usage": response.usage,
                        "reasoning_chars": response.reasoning_chars,
                    }
            except Exception as exc:
                response_text = ""
                provider_report = {
                    "model": attempt_model,
                    "error": f"{type(exc).__name__}:{exc}",
                }
            response_path = step_dir / f"a{attempt_index}.response.txt"
            response_path.write_text(response_text, encoding="utf-8")
            code = _extract_code(response_text)
            code_path = step_dir / f"a{attempt_index}.py"
            code_path.write_text(code, encoding="utf-8")
            required_side_inputs = [item for item in step.input_ids if item != step.state_id]
            original_value_required = requires_original_value_access(step.source_text)
            static_issues = validate_step_code(
                code,
                required_input_ids=required_side_inputs,
                allowed_input_ids=step.input_ids,
                allowed_dependency_ids=[item for item in step.dependencies if not item.startswith("input")],
                original_value_required=original_value_required,
                source_text=step.source_text,
            )
            execution_report: dict[str, Any] = {}
            validation_issues = list(static_issues)
            checkpoint_path = step_dir / "c.pkl"
            if not static_issues:
                execution_report = await asyncio.to_thread(
                    _run_step_worker,
                    step=step,
                    code_path=code_path,
                    checkpoint_path=checkpoint_path,
                    report_path=step_dir / f"a{attempt_index}.exec.json",
                    spec_path=step_dir / f"a{attempt_index}.spec.json",
                    workspace_manifest=workspace_manifest,
                    dependency_checkpoints=dependency_checkpoints,
                    timeout_sec=worker_timeout,
                )
                validation_issues.extend(
                    _validate_execution(
                        step,
                        execution_report,
                        checkpoint_path=checkpoint_path,
                        workspace_manifest=workspace_manifest,
                    )
                )
            attempt_report = {
                "attempt": attempt_index,
                "provider": provider_report,
                "static_issues": static_issues,
                "execution": execution_report,
                "validation_issues": validation_issues,
                "generation_source": (
                    "deterministic_physical_lowering"
                    if deterministic_lowering is not None
                    else "provider"
                ),
                "duration_ms": int((time.perf_counter() - attempt_started) * 1000),
                "response_path": str(response_path),
                "code_path": str(code_path),
            }
            attempts.append(attempt_report)
            transcript.append(
                {
                    "role": "incremental_compiler",
                    "node_id": step.node_id,
                    "attempt": attempt_index,
                    "model": attempt_model,
                    "text": response_text,
                    "validation_issues": validation_issues,
                }
            )
            if not validation_issues:
                code_by_node[step.node_id] = code
                dependency_checkpoints[step.node_id] = checkpoint_path
                dependency_profiles[step.node_id] = execution_report.get("output_profile") or {}
                step_succeeded = True
                break
            if deterministic_lowering is not None:
                break
            feedback = {
                "validation_issues": validation_issues,
                "execution_error": execution_report.get("error") if execution_report else "",
                "traceback": execution_report.get("traceback") if execution_report else "",
                "required_action": "Return a complete corrected apply_step function for this node only.",
            }
            previous_code = code
        step_report = {
            "node_id": step.node_id,
            "index": step.index,
            "logical_node_ids": step.logical_node_ids or [step.node_id],
            "model": attempt_model,
            "success": step_succeeded,
            "checkpoint_path": str(dependency_checkpoints.get(step.node_id) or ""),
            "attempts": attempts,
        }
        step_reports.append(step_report)
        if not step_succeeded:
            report = {
                "schema_version": "dataflow.sdk_incremental_pipeline.v1",
                "success": False,
                "route": asdict(route),
                "task_objective_sha256": __import__("hashlib").sha256(task_objective.encode("utf-8")).hexdigest(),
                "failed_node": step.node_id,
                "fallback_recommended": True,
                "physical_optimization": optimization_summary,
                "steps": step_reports,
                "duration_ms": int((time.perf_counter() - started) * 1000),
            }
            (root / "r.json").write_text(
                json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
            )
            return IncrementalPipelineResult(
                False,
                None,
                report,
                transcript=transcript,
                usage=usage,
                duration_ms=report["duration_ms"],
            )
    final_script = compose_final_script(
        steps=steps,
        code_by_node=code_by_node,
        workspace_manifest=workspace_manifest,
        output_contract=next(
            (item for item in tabular_ir.get("outputs") or [] if isinstance(item, dict)),
            {},
        ),
    )
    final_script_path = root / "s.py"
    final_script_path.write_text(final_script, encoding="utf-8")
    payload = SDKProcessingPayload(
        summary="Compiled and checkpoint-validated a public Typed IR operation pipeline.",
        task_contract={
            "execution_strategy": "incremental_typed_ir",
            "node_count": len(logical_steps),
            "physical_stage_count": len(steps),
            "final_artifact": "gt.csv",
        },
        operation_plan=[step.operation_plan_item() for step in steps]
        + (
            [
                {
                    "step": len(steps) + 1,
                    "node_id": "artifact_projection",
                    "operation": "project",
                    "inputs": [steps[-1].node_id],
                    "columns_or_keys": list(
                        next(
                            (item for item in tabular_ir.get("outputs") or [] if isinstance(item, dict)),
                            {},
                        ).get("ordered_columns")
                        or []
                    ),
                    "why": "Lower the explicit public output column contract.",
                }
            ]
            if next(
                (item for item in tabular_ir.get("outputs") or [] if isinstance(item, dict)),
                {},
            ).get("ordered_columns")
            else []
        ),
        operation_plan_source="incremental_public_typed_ir",
        final_script=final_script,
        output_files=["gt.csv"],
        self_checks=[
            "each operation was generated against one public IR node",
            "each node passed static no-IO checks and checkpoint execution",
            "row/cardinality and schema contracts were checked after each node",
            "the composed script rereads public inputs and executes the validated DAG deterministically",
        ],
        assumptions=[
            "no task id, evaluator output, Gold artifact, or Expected sheet was available to the compiler",
            "checkpoint files are trajectory evidence only and are not copied into the final output",
        ],
    )
    report = {
        "schema_version": "dataflow.sdk_incremental_pipeline.v1",
        "success": True,
        "route": asdict(route),
        "fallback_recommended": False,
        "physical_optimization": optimization_summary,
        "steps": step_reports,
        "composed_script_path": str(final_script_path),
        "duration_ms": int((time.perf_counter() - started) * 1000),
        "usage": usage,
    }
    (root / "r.json").write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    return IncrementalPipelineResult(
        True,
        payload,
        report,
        transcript=transcript,
        usage=usage,
        duration_ms=report["duration_ms"],
    )
