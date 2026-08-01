"""Correctness-first logical and physical planning for tabular agents."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

from .execution_router import attach_execution_route, build_execution_route
from .query_optimizer import build_join_optimizer_plan
from .schema_planner import attach_schema_plan, build_schema_plan


_PHYSICAL_DEFAULTS = {
    "map_values": "pandas_masked_map_or_replace",
    "fill_missing": "pandas_masked_fillna",
    "derive": "vectorized_pandas_expression",
    "split": "pandas_string_split_with_explicit_arity",
    "filter": "pandas_boolean_mask",
    "aggregate": "pandas_groupby_named_agg",
    "pivot": "pandas_pivot_table_explicit_index_columns_values",
    "append": "pandas_concat_schema_aligned",
    "concat_columns": "pandas_concat_axis_1_reset_index_row_position_alignment",
    "reorder_rows": "pandas_positional_row_permutation_with_profiled_bounds",
    "reorder_columns": "ordered_schema_position_swap",
    "project": "ordered_pandas_projection",
    "sort": "pandas_stable_mergesort",
    "format": "explicit_value_or_workbook_number_format",
    "workbook_edit": "openpyxl_targeted_range_edit",
    "transform": "model_lowered_vectorized_transform",
}


def _relationships(data_profiling: dict[str, Any] | None) -> list[dict[str, Any]]:
    raw = data_profiling if isinstance(data_profiling, dict) else {}
    return [item for item in raw.get("cross_table_relationships") or [] if isinstance(item, dict)]


def _node_inputs(node: dict[str, Any]) -> set[str]:
    result = {str(item).casefold() for item in node.get("input_tables") or []}
    for dependency in node.get("dependencies") or []:
        text = str(dependency).casefold()
        if text.startswith("input"):
            result.add(text)
    return result


def _join_binding(node: dict[str, Any]) -> dict[str, Any]:
    parameters = node.get("parameters") if isinstance(node.get("parameters"), dict) else {}
    join = parameters.get("join") if isinstance(parameters.get("join"), dict) else {}
    return join


def _candidate_keys(candidate: dict[str, Any], side: str) -> list[str]:
    plural = candidate.get(f"{side}_columns")
    if isinstance(plural, list) and plural:
        return [str(item) for item in plural if str(item)]
    singular = candidate.get(f"{side}_column")
    return [str(singular)] if singular else []


def _explicit_join_keys(binding: dict[str, Any]) -> tuple[list[str], list[str]]:
    left = [str(item) for item in binding.get("public_left_keys") or [] if str(item)]
    right = [str(item) for item in binding.get("public_right_keys") or [] if str(item)]
    if left and len(left) == len(right):
        return left, right
    pair = [str(item) for item in binding.get("public_key_pair") or [] if str(item)]
    if len(pair) == 2:
        if str(binding.get("key_mode") or "") == "composite_same_name":
            return pair, pair
        return [pair[0]], [pair[1]]
    if len(pair) > 2:
        return pair, pair
    return [], []


def _candidate_coverage(binding: dict[str, Any], candidate: dict[str, Any]) -> float:
    left = float(candidate.get("left_overlap_coverage") or 0.0)
    right = float(candidate.get("right_overlap_coverage") or 0.0)
    retention = str(binding.get("row_retention") or "unspecified")
    if retention == "left":
        return left
    if retention == "right":
        return right
    return min(left, right)


def _candidate_score(node: dict[str, Any], candidate: dict[str, Any]) -> tuple[float, list[str]]:
    score = 0.0
    reasons: list[str] = []
    inputs = _node_inputs(node)
    candidate_inputs = {str(candidate.get("left_input") or "").casefold(), str(candidate.get("right_input") or "").casefold()}
    if len(inputs) == 2 and candidate_inputs != inputs:
        return -100.0, ["rejected_input_pair_conflicts_with_public_rule"]
    if len(inputs) > 2 and not candidate_inputs.issubset(inputs):
        return -100.0, ["rejected_input_pair_outside_public_multiway_join"]
    if inputs and (candidate_inputs == inputs or candidate_inputs.issubset(inputs)):
        score += 4.0
        reasons.append("input_pair_matches_public_rule")
    binding = _join_binding(node)
    explicit_left, explicit_right = _explicit_join_keys(binding)
    explicit_left_folded = [item.casefold() for item in explicit_left]
    explicit_right_folded = [item.casefold() for item in explicit_right]
    candidate_left = [item.casefold() for item in _candidate_keys(candidate, "left")]
    candidate_right = [item.casefold() for item in _candidate_keys(candidate, "right")]
    exact_public = candidate_left == explicit_left_folded and candidate_right == explicit_right_folded
    reversed_public = candidate_left == explicit_right_folded and candidate_right == explicit_left_folded
    if explicit_left and exact_public:
        score += 10.0 + max(0, len(explicit_left) - 1)
        reasons.append("exact_public_composite_keys" if len(explicit_left) > 1 else "exact_public_key_pair")
    elif explicit_left and reversed_public:
        score += 9.5 + max(0, len(explicit_left) - 1)
        reasons.append("exact_public_composite_keys_reversed" if len(explicit_left) > 1 else "exact_public_key_pair_reversed")
    elif explicit_left:
        return -100.0, ["rejected_partial_or_conflicting_public_join_keys"]
    mentions = {str(item).casefold() for item in node.get("columns_read") or []}
    candidate_keys = candidate_left + candidate_right
    if candidate_keys and all(key in mentions for key in candidate_keys):
        score += 3.0
        reasons.append("both_keys_named_in_rule")
    overlap = _candidate_coverage(binding, candidate)
    name_similarity = float(candidate.get("name_similarity") or 0)
    both_key_like = bool(
        float(candidate.get("left_key_likelihood") or 0) >= 0.72
        and float(candidate.get("right_key_likelihood") or 0) >= 0.72
    )
    if not explicit_left and name_similarity < 0.45 and not (both_key_like and overlap >= 0.7):
        return -100.0, ["rejected_weak_semantic_key_evidence"]
    score += min(3.0, overlap * 3.0)
    if overlap >= 0.8:
        reasons.append("strong_retained_side_overlap" if str(binding.get("row_retention")) == "left" else "strong_public_value_overlap")
    retention = str(binding.get("row_retention") or "unspecified")
    if retention == "left" and candidate.get("right_unique"):
        score += 2.5
        reasons.append("right_side_unique_for_left_join")
    elif candidate.get("left_unique") or candidate.get("right_unique"):
        score += 1.5
        reasons.append("one_side_unique")
    if candidate.get("many_to_many"):
        score -= 5.0
        reasons.append("many_to_many_penalty")
    risk = _join_risk(candidate, binding)
    if not explicit_left and risk["level"] in {"medium", "high", "critical"}:
        score -= {"medium": 1.0, "high": 3.0, "critical": 6.0}[risk["level"]]
        reasons.append(f"{risk['level']}_cardinality_risk_penalty")
    return score, reasons


def _join_risk(candidate: dict[str, Any], binding: dict[str, Any] | None = None) -> dict[str, Any]:
    binding = binding if isinstance(binding, dict) else {}
    left_rows = int(candidate.get("left_rows") or 0)
    right_rows = int(candidate.get("right_rows") or 0)
    estimate_available = candidate.get("estimated_inner_rows") is not None
    estimated_rows = int(candidate.get("estimated_inner_rows") or 0)
    estimated_bytes = int(candidate.get("estimated_materialized_bytes_lower_bound") or 0)
    retention = str(binding.get("row_retention") or "unspecified")
    if retention == "left":
        reference_rows = left_rows
        estimated_output_rows = max(left_rows, estimated_rows)
    elif retention == "right":
        reference_rows = right_rows
        estimated_output_rows = max(right_rows, estimated_rows)
    elif retention == "full_outer":
        reference_rows = max(left_rows, right_rows)
        estimated_output_rows = max(reference_rows, estimated_rows)
    else:
        reference_rows = max(left_rows, right_rows)
        estimated_output_rows = estimated_rows
    expansion = estimated_output_rows / max(1, reference_rows)
    if not estimate_available or not left_rows or not right_rows:
        level = "unknown"
    elif estimated_bytes >= 1_000_000_000 or estimated_output_rows >= 5_000_000:
        level = "critical"
    elif candidate.get("many_to_many") and (estimated_output_rows >= 500_000 or expansion >= 3):
        level = "high"
    elif candidate.get("many_to_many") or expansion > 1.25:
        level = "medium"
    else:
        level = "low"
    if candidate.get("left_unique") and candidate.get("right_unique"):
        cardinality = "one_to_one"
    elif candidate.get("right_unique"):
        cardinality = "many_to_one"
    elif candidate.get("left_unique"):
        cardinality = "one_to_many"
    elif candidate.get("many_to_many"):
        cardinality = "many_to_many"
    else:
        cardinality = "unknown"
    return {
        "level": level,
        "estimated_rows": estimated_rows,
        "estimated_output_rows_lower_bound": estimated_output_rows,
        "estimated_materialized_bytes_lower_bound": estimated_bytes,
        "expansion_factor": round(expansion, 4),
        "expansion_reference": "retained_left_rows" if retention == "left" else "retained_right_rows" if retention == "right" else "larger_input_rows",
        "expected_key_cardinality": cardinality,
        "estimate_confidence": str(candidate.get("cardinality_confidence") or "exact_public_frequency_profile"),
        "many_to_many": bool(candidate.get("many_to_many")),
    }


_ENTITY_HELPER_SUFFIXES = (
    "_normalized",
    "_normalised",
    "_standardized",
    "_standardised",
    "_canonical",
    "_clean",
    "_norm",
    "_str",
)
_IDENTITY_ROOTS = {"id", "identifier", "key", "code", "uuid"}


def _profile_input_name(item: dict[str, Any], index: int) -> str:
    name = str(item.get("input_name") or "").casefold()
    if name:
        return name
    stem = Path(str(item.get("path") or "")).stem.casefold()
    return stem if re.fullmatch(r"input\d+", stem) else f"input{index}"


def _profiles_by_input(data_profiling: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    raw = data_profiling if isinstance(data_profiling, dict) else {}
    return {
        _profile_input_name(item, index): item
        for index, item in enumerate(raw.get("inputs") or [], start=1)
        if isinstance(item, dict)
    }


def _profile_columns_by_input(data_profiling: dict[str, Any] | None) -> dict[str, list[str]]:
    return {
        name: [str(column) for column in item.get("columns") or []]
        for name, item in _profiles_by_input(data_profiling).items()
    }


def _profile_rows(profile: dict[str, Any]) -> int:
    shape = profile.get("shape") if isinstance(profile.get("shape"), list) else []
    try:
        return int(shape[0]) if shape else 0
    except (TypeError, ValueError):
        return 0


def _compound_key_stats(profile: dict[str, Any], keys: list[str]) -> dict[str, Any]:
    folded = {item.casefold() for item in keys}
    if len(keys) == 1:
        row_count = _profile_rows(profile)
        unique_counts = profile.get("unique_counts") if isinstance(profile.get("unique_counts"), dict) else {}
        distinct = next(
            (int(value) for name, value in unique_counts.items() if str(name).casefold() in folded),
            0,
        )
        return {
            "distinct_count": distinct,
            "unique": bool(row_count and distinct == row_count),
            "profiled": bool(distinct or row_count == 0),
        }
    for item in profile.get("compound_key_profiles") or []:
        if not isinstance(item, dict):
            continue
        columns = [str(value) for value in item.get("columns") or []]
        if len(columns) != len(keys) or {value.casefold() for value in columns} != folded:
            continue
        uniqueness = float(item.get("uniqueness_ratio") or 0.0)
        return {
            "distinct_count": int(item.get("distinct_count") or 0),
            "unique": bool(uniqueness >= 0.999999 and int(item.get("null_row_count") or 0) == 0),
            "profiled": True,
        }
    return {"distinct_count": 0, "unique": False, "profiled": False}


def _node_input_order(node: dict[str, Any]) -> list[str]:
    values = list(node.get("dependencies") or []) + list(node.get("input_tables") or [])
    return list(
        dict.fromkeys(
            str(item).casefold()
            for item in values
            if str(item).casefold().startswith("input")
        )
    )


def _oriented_relationship(
    relationships: list[dict[str, Any]],
    *,
    left_input: str,
    right_input: str,
    left_key: str,
    right_key: str,
) -> dict[str, Any] | None:
    for item in relationships:
        item_left = str(item.get("left_input") or "").casefold()
        item_right = str(item.get("right_input") or "").casefold()
        item_left_key = str(item.get("left_column") or "").casefold()
        item_right_key = str(item.get("right_column") or "").casefold()
        if (
            item_left == left_input
            and item_right == right_input
            and item_left_key == left_key.casefold()
            and item_right_key == right_key.casefold()
        ):
            return dict(item)
        if (
            item_left == right_input
            and item_right == left_input
            and item_left_key == right_key.casefold()
            and item_right_key == left_key.casefold()
        ):
            result = dict(item)
            for suffix in (
                "input",
                "column",
                "rows",
                "distinct",
                "key_likelihood",
                "unique",
                "overlap_coverage",
            ):
                left_name = f"left_{suffix}"
                right_name = f"right_{suffix}"
                result[left_name], result[right_name] = result.get(right_name), result.get(left_name)
            return result
    return None


def _explicit_composite_candidate(
    node: dict[str, Any],
    relationships: list[dict[str, Any]],
    data_profiling: dict[str, Any] | None,
) -> dict[str, Any] | None:
    binding = _join_binding(node)
    left_keys, right_keys = _explicit_join_keys(binding)
    inputs = _node_input_order(node)
    if len(inputs) != 2 or len(left_keys) <= 1 or len(left_keys) != len(right_keys):
        return None
    components = [
        _oriented_relationship(
            relationships,
            left_input=inputs[0],
            right_input=inputs[1],
            left_key=left_key,
            right_key=right_key,
        )
        for left_key, right_key in zip(left_keys, right_keys)
    ]
    present = [item for item in components if item is not None]
    profiles = _profiles_by_input(data_profiling)
    left_profile = profiles.get(inputs[0], {})
    right_profile = profiles.get(inputs[1], {})
    left_rows = _profile_rows(left_profile) or max((int(item.get("left_rows") or 0) for item in present), default=0)
    right_rows = _profile_rows(right_profile) or max((int(item.get("right_rows") or 0) for item in present), default=0)
    left_joint = _compound_key_stats(left_profile, left_keys)
    right_joint = _compound_key_stats(right_profile, right_keys)
    left_unique = bool(left_joint["unique"] or any(item.get("left_unique") for item in present))
    right_unique = bool(right_joint["unique"] or any(item.get("right_unique") for item in present))
    estimates = [int(item.get("estimated_inner_rows") or 0) for item in present if item.get("estimated_inner_rows") is not None]
    estimate = min(estimates) if len(present) == len(components) and estimates else None
    byte_estimates = [
        int(item.get("estimated_materialized_bytes_lower_bound") or 0)
        for item in present
        if item.get("estimated_materialized_bytes_lower_bound") is not None
    ]
    coverage_left = min((float(item.get("left_overlap_coverage") or 0.0) for item in present), default=0.0)
    coverage_right = min((float(item.get("right_overlap_coverage") or 0.0) for item in present), default=0.0)
    many_to_many = bool(
        estimate is not None
        and not left_unique
        and not right_unique
        and estimate > max(left_rows, right_rows) * 1.5
    )
    return {
        "candidate_kind": "explicit_composite_public_key",
        "left_input": inputs[0],
        "right_input": inputs[1],
        "left_column": left_keys[0],
        "right_column": right_keys[0],
        "left_columns": left_keys,
        "right_columns": right_keys,
        "key_arity": len(left_keys),
        "component_relationships": present,
        "profiled_component_count": len(present),
        "left_rows": left_rows,
        "right_rows": right_rows,
        "left_distinct": int(left_joint["distinct_count"] or 0),
        "right_distinct": int(right_joint["distinct_count"] or 0),
        "left_unique": left_unique,
        "right_unique": right_unique,
        "left_overlap_coverage": coverage_left,
        "right_overlap_coverage": coverage_right,
        "left_key_likelihood": min((float(item.get("left_key_likelihood") or 0.0) for item in present), default=0.0),
        "right_key_likelihood": min((float(item.get("right_key_likelihood") or 0.0) for item in present), default=0.0),
        "name_similarity": min((float(item.get("name_similarity") or 0.0) for item in present), default=1.0),
        "estimated_inner_rows": estimate,
        "estimated_materialized_bytes_lower_bound": min(byte_estimates) if len(byte_estimates) == len(components) and byte_estimates else 0,
        "many_to_many": many_to_many,
        "cardinality_confidence": (
            "component_frequency_upper_bound_with_joint_uniqueness"
            if len(present) == len(components) and (left_joint["profiled"] or right_joint["profiled"])
            else "component_frequency_upper_bound"
            if len(present) == len(components)
            else "partial_public_profile_requires_runtime_preflight"
        ),
    }


def _entity_helper_root(column: str) -> tuple[str, str]:
    lowered = column.casefold()
    for suffix in _ENTITY_HELPER_SUFFIXES:
        if lowered.endswith(suffix) and len(lowered) > len(suffix):
            return lowered[: -len(suffix)], suffix
    return lowered, ""


def _entity_resolution_physical_plan(
    node: dict[str, Any],
    data_profiling: dict[str, Any] | None,
) -> dict[str, Any] | None:
    binding = _join_binding(node)
    mode = str(binding.get("entity_resolution_mode") or "none")
    if mode == "none":
        return None
    retention = str(binding.get("row_retention") or "unspecified")
    join_type = (
        "outer"
        if retention == "full_outer" or mode == "integrated_union"
        else "left"
        if retention == "left"
        else "inner"
    )
    inputs = [
        str(item).casefold()
        for item in node.get("dependencies") or node.get("input_tables") or []
        if str(item).casefold().startswith("input")
    ]
    inputs = list(dict.fromkeys(inputs))
    if len(inputs) != 2:
        return {
            "implementation": "staged_public_entity_resolution",
            "join_type": join_type,
            "status": "needs_two_public_entity_inputs",
            "entity_resolution_contract": {
                "mode": mode,
                "preserve_unmatched_entities": mode == "integrated_union",
                "preserve_unmatched_left": join_type in {"left", "outer"},
                "prohibit_unconstrained_fuzzy_cartesian_join": True,
            },
        }
    columns_by_input = _profile_columns_by_input(data_profiling)
    left_columns = columns_by_input.get(inputs[0], [])
    right_columns = columns_by_input.get(inputs[1], [])
    right_by_name = {item.casefold(): item for item in right_columns}
    source = str(node.get("source_text") or "").casefold()
    candidates: list[dict[str, Any]] = []
    explicit_left = [str(item) for item in binding.get("public_left_keys") or []]
    explicit_right = [str(item) for item in binding.get("public_right_keys") or []]
    if explicit_left and len(explicit_left) == len(explicit_right):
        candidates.extend(
            {
                "left_column": left_column,
                "right_column": right_column,
                "semantic_root": _entity_helper_root(left_column)[0],
                "normalization_helper": False,
                "public_evidence": "exact key named by public entity rule",
            }
            for left_column, right_column in zip(explicit_left, explicit_right)
        )
    else:
        for left_column in left_columns:
            right_column = right_by_name.get(left_column.casefold())
            if not right_column:
                continue
            root, suffix = _entity_helper_root(left_column)
            root_named = bool(re.search(rf"(?<![a-z0-9_]){re.escape(root)}(?:s)?(?![a-z0-9_])", source))
            identity_helper = root in _IDENTITY_ROOTS and bool(suffix)
            semantic_helper = bool(suffix and root_named)
            if not (identity_helper or semantic_helper):
                continue
            candidates.append(
                {
                    "left_column": left_column,
                    "right_column": right_column,
                    "semantic_root": root,
                    "normalization_helper": bool(suffix),
                    "public_evidence": "shared identity helper" if identity_helper and not root_named else "attribute named by public entity rule",
                }
            )
    candidates.sort(
        key=lambda item: (
            0 if str(item.get("semantic_root")) in _IDENTITY_ROOTS else 1,
            source.find(str(item.get("semantic_root"))) if str(item.get("semantic_root")) in source else 10**9,
        )
    )
    left_keys = [str(item["left_column"]) for item in candidates]
    right_keys = [str(item["right_column"]) for item in candidates]
    return {
        "implementation": "staged_normalized_entity_resolution_with_match_coalescing",
        "join_type": join_type,
        "left_input": inputs[0],
        "right_input": inputs[1],
        "left_keys": left_keys,
        "right_keys": right_keys,
        "validate": "joint_key_cardinality_then_bounded_ambiguity_assignment",
        "risk": {"level": "unknown", "reason": "entity-match cardinality requires joint public profiling"},
        "status": "planned" if candidates else "needs_public_entity_key_evidence",
        "exact_public_binding": False,
        "entity_resolution_contract": {
            "mode": mode,
            "candidate_normalized_key_pairs": candidates,
            "public_normalization": {
                "casefold": bool(re.search(r"case[- ]insensitive|ignore\s+case", source)),
                "trim_whitespace": bool(re.search(r"trim(?:med)?\s+whitespace|strip\s+whitespace", source)),
                "keep_source_payload_unchanged": True,
            },
            "preserve_unmatched_entities": mode == "integrated_union",
            "preserve_unmatched_left": join_type in {"left", "outer"},
            "coalesce_matched_payload_once": True,
            "deduplicate_scope": "exact duplicate entity records after match coalescing only when public text requests deduplication",
            "fuzzy_fallback": (
                "for unmatched rows only, compare public named attributes inside a stable identifier/blocking partition; "
                "accept a one-to-one match only above an explicit threshold and ambiguity margin"
            ),
            "prohibit_unconstrained_fuzzy_cartesian_join": True,
            "prohibit_cost_only_key_substitution": True,
        },
        "required_checks": [
            "profile joint distinct counts, null tuples, overlap, and duplicate multiplicity for the candidate composite",
            "retain unmatched rows exactly as required by the public left/full-outer row-retention contract",
            "record exact, fuzzy, ambiguous, and unmatched counts before materialization",
        ],
    }


def _join_physical_choice(node: dict[str, Any], candidate: dict[str, Any] | None) -> dict[str, Any]:
    binding = _join_binding(node)
    retention = str(binding.get("row_retention") or "unspecified")
    how = (
        "left"
        if retention == "left"
        else "inner"
        if retention == "matched_only"
        else "outer"
        if retention == "full_outer"
        else "public_rule_bound"
    )
    key_mode = str(binding.get("key_mode") or "")
    if key_mode == "composite_same_name" and candidate is None:
        left_keys = [str(item) for item in binding.get("public_left_keys") or []]
        right_keys = [str(item) for item in binding.get("public_right_keys") or []]
        return {
            "implementation": "pandas_composite_key_merge_with_cardinality_ledger",
            "join_type": how,
            "left_keys": left_keys,
            "right_keys": right_keys,
            "validate": "public_composite_cardinality_bound",
            "risk": {"level": "unknown", "reason": "compound-key cardinality requires joint public profiling"},
            "status": "planned" if left_keys and right_keys else "needs_public_key_evidence",
            "exact_public_binding": True,
            "required_checks": [
                "profile joint distinct counts and null tuples for the full composite key",
                "use every public composite key component on both sides",
                "log actual output cardinality before downstream materialization",
            ],
        }
    if candidate is None:
        left_keys = [str(item) for item in binding.get("public_left_keys") or []]
        right_keys = [str(item) for item in binding.get("public_right_keys") or []]
        if left_keys and right_keys:
            return {
                "implementation": "public_key_bound_intermediate_merge_with_cardinality_ledger",
                "join_type": how,
                "left_keys": left_keys,
                "right_keys": right_keys,
                "validate": "profile_current_intermediate_cardinality_before_merge",
                "risk": {"level": "unknown", "reason": "intermediate cardinality is computed at runtime from the public plan"},
                "status": "planned",
                "exact_public_binding": True,
                "required_checks": [
                    "bind keys to the current intermediate and named side input without substituting a raw-table candidate",
                    "measure current left/right distinct key tuples before materialization",
                    "assert row retention and payload schema after the merge",
                ],
            }
        return {
            "implementation": "deferred_join_key_binding",
            "join_type": how,
            "status": "needs_public_key_evidence",
            "required_checks": ["bind exact left/right keys", "measure overlap", "measure duplicate multiplicity"],
        }
    risk = _join_risk(candidate, binding)
    exact_public_binding = any(
        reason
        in {
            "exact_public_key_pair",
            "exact_public_key_pair_reversed",
            "exact_public_composite_keys",
            "exact_public_composite_keys_reversed",
        }
        for reason in candidate.get("selection_reasons") or []
    )
    pre_join_group_keys = {str(item).casefold() for item in binding.get("pre_join_group_keys") or []}
    left_keys = _candidate_keys(candidate, "left")
    right_keys = _candidate_keys(candidate, "right")
    candidate_keys = {str(item).casefold() for item in left_keys + right_keys}
    aggregate_proves_unique = bool(pre_join_group_keys and candidate_keys.issubset(pre_join_group_keys))
    if aggregate_proves_unique:
        implementation = "pandas_groupby_then_merge_one_to_one_validate"
        validate = "one_to_one"
    elif candidate.get("left_unique") and candidate.get("right_unique"):
        implementation = "pandas_merge_one_to_one_validate"
        validate = "one_to_one"
    elif candidate.get("right_unique") and how == "left":
        implementation = "pandas_merge_many_to_one_validate"
        validate = "many_to_one"
    elif candidate.get("left_unique") and how == "inner":
        implementation = "pandas_merge_one_to_many_validate"
        validate = "one_to_many"
    elif candidate.get("right_unique") and how in {"inner", "public_rule_bound"}:
        implementation = "pandas_merge_many_to_one_validate"
        validate = "many_to_one"
    elif risk["level"] == "high" and exact_public_binding:
        implementation = "pandas_projected_merge_with_budget_guard"
        validate = "many_to_many_public_key_explicit"
    elif risk["level"] in {"high", "critical"}:
        implementation = "guarded_join_replan_before_materialization"
        validate = "many_to_many_requires_public_justification"
    else:
        implementation = "pandas_merge_with_cardinality_ledger"
        validate = "many_to_many" if candidate.get("many_to_many") else "public_cardinality_bound"
    return {
        "implementation": implementation,
        "join_type": how,
        "left_input": candidate.get("left_input"),
        "right_input": candidate.get("right_input"),
        "left_key": left_keys[0] if len(left_keys) == 1 else None,
        "right_key": right_keys[0] if len(right_keys) == 1 else None,
        "left_keys": left_keys,
        "right_keys": right_keys,
        "key_arity": len(left_keys),
        "validate": validate,
        "risk": risk,
        "status": "replan_required" if risk["level"] == "critical" else "planned",
        "exact_public_binding": exact_public_binding,
        "aggregate_proves_unique_before_join": aggregate_proves_unique,
        "join_constraints": {
            "allowed_join_types": [how] if how != "public_rule_bound" else ["inner", "left", "outer"],
            "required_validate": validate,
            "prohibit_partial_composite_key": len(left_keys) > 1,
            "prohibit_cartesian_join": True,
            "preserved_side": "left" if how == "left" else "both" if how == "outer" else "matched_rows",
            "preferred_hash_build_input": (
                candidate.get("left_input")
                if int(candidate.get("left_rows") or 0) <= int(candidate.get("right_rows") or 0)
                else candidate.get("right_input")
            ),
            "replan_before_materialization": risk["level"] in {"high", "critical"} and not exact_public_binding,
        },
        "required_checks": [
            "normalize representation in helper keys without changing source payload",
            "use every public composite key component in the same merge when key arity is greater than one",
            "log left/right row count, joint distinct key count, overlap, and expected output rows before merge",
            "assert actual output cardinality against the public row-set contract",
            "project each input to columns required by downstream nodes before a high-cardinality merge",
        ],
    }


def _logical_node(
    node: dict[str, Any],
    relationships: list[dict[str, Any]],
    data_profiling: dict[str, Any] | None,
) -> dict[str, Any]:
    primary = str(node.get("primary_operation") or "transform")
    result: dict[str, Any] = {
        "node_id": node.get("node_id"),
        "source_rule": node.get("source_rule"),
        "logical_operator": primary,
        "dependencies": list(node.get("dependencies") or []),
        "rowset_semantics": node.get("rowset_semantics"),
        "grain_after": node.get("grain_after"),
        "column_lineage": {
            "reads": list(node.get("columns_read") or []),
            "creates": list(node.get("columns_created") or []),
            "removes": list(node.get("columns_removed") or []),
        },
        "ordering_effect": node.get("ordering_effect"),
        "null_policy": node.get("null_policy"),
        "rewrite_policy": "sequence_locked" if not node.get("can_reorder") else "semantics_preserving_only",
    }
    if primary == "join" or "join" in (node.get("operations") or []):
        ranked = []
        rejected = []
        rule_dependencies = [
            str(item).casefold()
            for item in node.get("dependencies") or []
            if str(item).casefold().startswith("rule_")
        ]
        direct_inputs = _node_inputs(node)
        candidate_pool = list(relationships) if len(direct_inputs) >= 2 and not rule_dependencies else []
        composite = _explicit_composite_candidate(node, candidate_pool, data_profiling)
        if composite is not None:
            candidate_pool.insert(0, composite)
        for candidate in candidate_pool:
            score, reasons = _candidate_score(node, candidate)
            if score <= 0:
                rejected_item = dict(candidate)
                rejected_item["optimizer_score"] = round(score, 4)
                rejected_item["rejection_reasons"] = reasons
                rejected_item["risk"] = _join_risk(candidate, _join_binding(node))
                rejected.append(rejected_item)
                continue
            item = dict(candidate)
            item["optimizer_score"] = round(score, 4)
            item["selection_reasons"] = reasons
            item["risk"] = _join_risk(candidate, _join_binding(node))
            ranked.append(item)
        ranked.sort(key=lambda item: (-float(item["optimizer_score"]), {"low": 0, "medium": 1, "high": 2, "critical": 3}.get(item["risk"]["level"], 4)))
        selected = ranked[0] if ranked else None
        result["join_candidates"] = ranked[:8]
        rejected.sort(
            key=lambda item: (
                {"critical": 0, "high": 1, "medium": 2, "low": 3}.get(item["risk"]["level"], 4),
                -int(item.get("estimated_inner_rows") or 0),
            )
        )
        result["rejected_join_candidates"] = rejected[:12]
        result["selected_public_binding"] = selected
        result["physical_plan"] = (
            _entity_resolution_physical_plan(node, data_profiling)
            or _join_physical_choice(node, selected)
        )
    else:
        result["physical_plan"] = {
            "implementation": _PHYSICAL_DEFAULTS.get(primary, _PHYSICAL_DEFAULTS["transform"]),
            "status": "planned",
        }
    result["validation_contract"] = {
        "before": ["required columns exist", "input grain is recorded"],
        "after": [
            f"rowset follows {node.get('rowset_semantics') or 'public rule'}",
            "created/removed columns match the node lineage",
            "null and ordering effects match public semantics",
        ],
    }
    return result


def _candidate_order_key(candidate: dict[str, Any]) -> tuple[int, int, float]:
    risk = candidate.get("risk") if isinstance(candidate.get("risk"), dict) else {}
    return (
        {"low": 0, "medium": 1, "unknown": 2, "high": 3, "critical": 4}.get(str(risk.get("level")), 5),
        int(risk.get("estimated_output_rows_lower_bound") or candidate.get("estimated_inner_rows") or 0),
        -float(candidate.get("optimizer_score") or 0.0),
    )


def _safe_multiway_sequence(
    *,
    inputs: list[str],
    candidates: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    edges = sorted(
        (
            item
            for item in candidates
            if str((item.get("risk") or {}).get("level")) in {"low", "medium"}
            and (item.get("risk") or {}).get("estimated_output_rows_lower_bound") is not None
        ),
        key=_candidate_order_key,
    )
    if not edges:
        return []
    sequence: list[dict[str, Any]] = []
    connected: set[str] = set()
    remaining = set(inputs)
    while remaining:
        edge = next(
            (
                item
                for item in edges
                if {
                    str(item.get("left_input") or "").casefold(),
                    str(item.get("right_input") or "").casefold(),
                }.issubset(set(inputs))
                and (
                    not connected
                    or len(
                        {
                            str(item.get("left_input") or "").casefold(),
                            str(item.get("right_input") or "").casefold(),
                        }
                        & connected
                    )
                    == 1
                )
                and not {
                    str(item.get("left_input") or "").casefold(),
                    str(item.get("right_input") or "").casefold(),
                }.issubset(connected)
            ),
            None,
        )
        if edge is None:
            return []
        pair = {
            str(edge.get("left_input") or "").casefold(),
            str(edge.get("right_input") or "").casefold(),
        }
        connected.update(pair)
        remaining = set(inputs) - connected
        sequence.append(
            {
                "left_input": edge.get("left_input"),
                "right_input": edge.get("right_input"),
                "left_keys": _candidate_keys(edge, "left"),
                "right_keys": _candidate_keys(edge, "right"),
                "risk": (edge.get("risk") or {}).get("level"),
                "estimated_output_rows_lower_bound": (edge.get("risk") or {}).get(
                    "estimated_output_rows_lower_bound"
                ),
            }
        )
    return sequence if connected == set(inputs) else []


def _annotate_join_order_constraints(
    *,
    logical_nodes: list[dict[str, Any]],
    ir_nodes: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    ir_by_id = {str(item.get("node_id")): item for item in ir_nodes}
    for sequence_index, logical in enumerate(logical_nodes, start=1):
        if logical.get("logical_operator") != "join":
            continue
        ir_node = ir_by_id.get(str(logical.get("node_id")), {})
        dependencies = [str(item).casefold() for item in logical.get("dependencies") or []]
        raw_inputs = _node_input_order(ir_node)
        rule_dependencies = [item for item in dependencies if item.startswith("rule_")]
        binding = _join_binding(ir_node)
        retention = str(binding.get("row_retention") or "unspecified")
        associative_inner = bool(
            len(raw_inputs) > 2
            and not rule_dependencies
            and retention == "matched_only"
            and str(binding.get("entity_resolution_mode") or "none") == "none"
        )
        pair_sequence = (
            _safe_multiway_sequence(
                inputs=raw_inputs,
                candidates=[item for item in logical.get("join_candidates") or [] if isinstance(item, dict)],
            )
            if associative_inner
            else []
        )
        reorderable = bool(pair_sequence and len(pair_sequence) == len(raw_inputs) - 1)
        constraint = {
            "node_id": logical.get("node_id"),
            "sequence_index": sequence_index,
            "dependency_order": dependencies,
            "must_execute_after": rule_dependencies,
            "reorder_scope": "associative_inner_raw_inputs_only" if reorderable else "none",
            "order_locked": not reorderable,
            "lock_reason": (
                "public_rule_or_intermediate_dependency_order"
                if not associative_inner
                else "public_profile_does_not_connect_every_input_with_safe_key_evidence"
                if not reorderable
                else ""
            ),
            "preserve_left_anchor": retention == "left",
            "recommended_pair_sequence": pair_sequence,
            "constraints": [
                "never move a join across a numbered rule or derived intermediate dependency",
                "never reorder left/full-outer/entity-resolution joins",
                "cost-based order may choose only among public-key-equivalent inner joins",
                "each materialized join must pass its key-cardinality and expansion guard",
            ],
        }
        physical = logical.get("physical_plan") if isinstance(logical.get("physical_plan"), dict) else {}
        physical["join_order_constraints"] = constraint
        logical["physical_plan"] = physical
        result.append(constraint)
    return result


def _optimizer_passes(tabular_ir: dict[str, Any]) -> list[dict[str, Any]]:
    numbered = bool(tabular_ir.get("numbered_rules"))
    return [
        {
            "pass": "dependency_and_column_lifecycle_validation",
            "applied": True,
            "effect": "locks rule dependencies, local/downstream ordered schemas, created/removed columns, and grain transitions",
        },
        {
            "pass": "filter_projection_pushdown",
            "applied": not numbered,
            "effect": "disabled for numbered cumulative rules unless equivalence is proven" if numbered else "eligible only for unused columns and independent filters",
        },
        {
            "pass": "join_binding_and_order",
            "applied": True,
            "effect": "ranks complete public key vectors, estimates retained-side expansion, and locks unsafe join reorderings",
        },
        {
            "pass": "sort_coalescing",
            "applied": False,
            "effect": "keeps public sort points because later append/join/pivot may invalidate order",
        },
        {
            "pass": "resource_guard_insertion",
            "applied": True,
            "effect": "places cardinality checks before joins and other materializing operators",
        },
    ]


def _annotate_column_liveness(
    *,
    logical_nodes: list[dict[str, Any]],
    ir_nodes: list[dict[str, Any]],
) -> None:
    """Attach a conservative backwards column-use ledger.

    The ledger is advisory unless a public projection is explicit.  Its main
    purpose is to let code generation reduce row width before expensive joins
    without deleting columns that a later rule still consumes.
    """

    live: set[str] = set()
    for index in range(min(len(logical_nodes), len(ir_nodes)) - 1, -1, -1):
        logical = logical_nodes[index]
        ir_node = ir_nodes[index]
        lineage = logical.get("column_lineage") if isinstance(logical.get("column_lineage"), dict) else {}
        reads = {str(item) for item in lineage.get("reads") or [] if str(item)}
        creates = {str(item) for item in lineage.get("creates") or [] if str(item)}
        removes = {str(item) for item in lineage.get("removes") or [] if str(item)}
        logical["downstream_required_columns"] = sorted(live)
        physical = logical.get("physical_plan") if isinstance(logical.get("physical_plan"), dict) else {}
        keys: set[str] = set()
        for key_name in ("left_key", "right_key"):
            value = physical.get(key_name)
            if value:
                keys.add(str(value))
        physical["projection_before_materialization"] = {
            "required_columns": sorted(reads | live | keys),
            "mode": "conservative_public_liveness",
            "may_drop_other_columns": bool(
                logical.get("logical_operator") in {"join", "aggregate", "pivot", "concat_columns"}
                and not reuses_all_columns(ir_node)
            ),
            "constraint": "never drop a column named by a later public rule or final projection",
        }
        logical["physical_plan"] = physical
        live = (live - creates | reads) - removes


def reuses_all_columns(node: dict[str, Any]) -> bool:
    text = str(node.get("source_text") or "").casefold()
    return any(
        phrase in text
        for phrase in (
            "retain all columns",
            "retaining all columns",
            "keep all columns",
            "output all columns",
        )
    )


def build_tabular_optimizer_plan(
    *,
    task_objective: str,
    data_profiling: dict[str, Any] | None,
    tabular_ir: dict[str, Any],
) -> dict[str, Any]:
    relationships = _relationships(data_profiling)
    logical_nodes = [
        _logical_node(node, relationships, data_profiling)
        for node in tabular_ir.get("nodes") or []
        if isinstance(node, dict)
    ]
    ir_nodes = [node for node in tabular_ir.get("nodes") or [] if isinstance(node, dict)]
    schema_plan = build_schema_plan(data_profiling=data_profiling, tabular_ir=tabular_ir)
    attach_schema_plan(logical_nodes, schema_plan)
    _annotate_column_liveness(logical_nodes=logical_nodes, ir_nodes=ir_nodes)
    execution_route = build_execution_route(
        task_objective=task_objective,
        data_profiling=data_profiling,
        tabular_ir=tabular_ir,
        logical_plan=logical_nodes,
    )
    attach_execution_route(logical_nodes, execution_route)
    join_order_plan = _annotate_join_order_constraints(logical_nodes=logical_nodes, ir_nodes=ir_nodes)
    join_nodes = [node for node in logical_nodes if node.get("logical_operator") == "join"]
    critical = [
        node
        for node in join_nodes
        if ((node.get("physical_plan") or {}).get("risk") or {}).get("level") == "critical"
    ]
    unresolved = [
        node
        for node in join_nodes
        if (node.get("physical_plan") or {}).get("status") in {"needs_public_key_evidence", "replan_required"}
    ]
    legacy_join_plan = build_join_optimizer_plan(task_objective=task_objective, data_profiling=data_profiling)
    plan: dict[str, Any] = {
        "schema_version": "dataflow.sdk_tabular_optimizer_plan.v1",
        "stage": "pre_generation",
        "objective": [
            "semantic_correctness",
            "public_contract_compliance",
            "bounded_peak_memory",
            "bounded_runtime",
            "implementation_simplicity",
        ],
        "tabular_ir_schema_version": tabular_ir.get("schema_version"),
        "logical_plan": logical_nodes,
        "optimizer_passes": _optimizer_passes(tabular_ir),
        "global_risk": {
            "critical_join_count": len(critical),
            "unresolved_join_count": len(unresolved),
            "requires_replan_before_execution": bool(critical),
        },
        "execution_route": execution_route,
        "join_order_plan": join_order_plan,
        "schema_plan": schema_plan,
        "model_plan_requirements": {
            "one_entry_per_ir_node": True,
            "required_fields": [
                "node_id",
                "operation",
                "inputs",
                "columns_or_keys",
                "row_grain_after",
                "cardinality_check",
                "physical_implementation",
            ],
            "lowering_rule": "final_script must implement this operation order and cite any justified deviation",
        },
        "pre_execution_gates": [
            "model operation plan covers every high-confidence IR node",
            "script merge keys and join type conform to public bindings",
            "critical many-to-many candidates are replanned before materialization",
            "every composite public key is lowered atomically; no subset-key merge is allowed",
            "join order follows the public dependency DAG except for profile-supported associative inner multiway joins",
            "generated code follows the routed execution engine or records a bounded semantics-equivalent fallback",
            "groupby/pivot grain and final projection are explicit",
            "local intermediate retention is separated from downstream join payload and final schema",
            "every output artifact path is under output_path_dir",
        ],
        "legacy_join_estimate": legacy_join_plan,
        "policy": {
            "public_data_only": True,
            "gold_or_evaluator_used": False,
            "cost_cannot_override_semantics": True,
            "dedup_or_preaggregation_requires_public_evidence": True,
        },
    }
    canonical = json.dumps(plan, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    plan["plan_sha256"] = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return plan
