"""Ordered schema and lineage planning for public Tabular IR.

The planner models each rule's local schema separately from the final schema.
This prevents a side-branch retention rule from leaking every column into the
main result and gives joins/appends a canonical current-result schema.
"""

from __future__ import annotations

import re
from typing import Any


_TOKEN_ALIASES = {
    "id": "identifier",
    "ids": "identifier",
    "identifiers": "identifier",
    "deg": "degree",
    "avg": "average",
    "min": "minimum",
    "max": "maximum",
    "num": "number",
    "no": "number",
    "qty": "quantity",
    "amt": "amount",
    "pct": "percentage",
    "lat": "latitude",
    "lon": "longitude",
    "lng": "longitude",
}
_LABEL_NOISE = {"column", "columns", "field", "fields", "value", "values", "the"}


def _dedupe(values: list[str]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for value in values:
        text = str(value or "")
        marker = text.casefold()
        if text and marker not in seen:
            seen.add(marker)
            result.append(text)
    return result


def _profile_schemas(data_profiling: dict[str, Any] | None) -> dict[str, list[str]]:
    raw = data_profiling if isinstance(data_profiling, dict) else {}
    result: dict[str, list[str]] = {}
    for index, item in enumerate(raw.get("inputs") or [], start=1):
        if not isinstance(item, dict):
            continue
        name = str(item.get("input_name") or f"input{item.get('input_index') or index}").casefold()
        result[name] = [str(column) for column in item.get("columns") or []]
    return result


def _profile_origin_states(
    data_profiling: dict[str, Any] | None,
) -> dict[str, dict[str, list[dict[str, Any]]]]:
    raw = data_profiling if isinstance(data_profiling, dict) else {}
    result: dict[str, dict[str, list[dict[str, Any]]]] = {}
    for index, item in enumerate(raw.get("inputs") or [], start=1):
        if not isinstance(item, dict):
            continue
        input_index = int(item.get("input_index") or index)
        input_name = str(item.get("input_name") or f"input{input_index}").casefold()
        profiles = {
            str(profile.get("name") or "").casefold(): profile
            for profile in item.get("column_profiles") or []
            if isinstance(profile, dict) and profile.get("name")
        }
        columns: dict[str, list[dict[str, Any]]] = {}
        for column in item.get("columns") or []:
            name = str(column)
            profile = profiles.get(name.casefold()) or {}
            row_count = int(profile.get("row_count") or item.get("row_count") or 0)
            non_null_count = int(profile.get("non_null_count") or 0)
            blank_count = int(profile.get("blank_string_count") or 0)
            string_summary = profile.get("string_summary") if isinstance(profile.get("string_summary"), dict) else {}
            trim_count = int(string_summary.get("trim_changed_count") or 0)
            casefold_count = int(string_summary.get("casefold_collision_count") or 0)
            denominator = max(1, row_count)
            quality_score = (
                4.0 * non_null_count / denominator
                + 1.0 * (1.0 - blank_count / denominator)
                + 1.0 * (1.0 - trim_count / denominator)
                + 1.0 * (1.0 - casefold_count / denominator)
            )
            columns[name.casefold()] = [
                {
                    "input": input_name,
                    "input_index": input_index,
                    "column": name,
                    "physical_dtype": str(profile.get("physical_dtype") or ""),
                    "row_count": row_count,
                    "non_null_count": non_null_count,
                    "blank_string_count": blank_count,
                    "trim_changed_count": trim_count,
                    "casefold_collision_count": casefold_count,
                    "public_quality_score": round(quality_score, 6),
                }
            ]
        result[input_name] = columns
    return result


def _candidate_rank(candidate: dict[str, Any]) -> tuple[float, int, int, int]:
    return (
        float(candidate.get("public_quality_score") or 0.0),
        int(candidate.get("non_null_count") or 0),
        int(candidate.get("row_count") or 0),
        -int(candidate.get("input_index") or 10**6),
    )


def _attach_overlap_resolution_contracts(
    *,
    nodes: list[dict[str, Any]],
    contracts: list[dict[str, Any]],
    data_profiling: dict[str, Any] | None,
) -> None:
    origins = _profile_origin_states(data_profiling)
    for node, contract in zip(nodes, contracts):
        node_id = str(node.get("node_id") or "").casefold()
        current = str(contract.get("current_input") or "").casefold()
        sides = [str(item).casefold() for item in contract.get("side_inputs") or []]
        current_origins = origins.get(current) or {}
        merged = {key: [dict(item) for item in values] for key, values in current_origins.items()}
        collisions: set[str] = set()
        for side in sides:
            for key, candidates in (origins.get(side) or {}).items():
                if key in merged:
                    collisions.add(key)
                merged.setdefault(key, [])
                for candidate in candidates:
                    marker = (candidate.get("input"), candidate.get("column"))
                    if marker not in {(item.get("input"), item.get("column")) for item in merged[key]}:
                        merged[key].append(dict(candidate))
        after = {str(item).casefold() for item in contract.get("ordered_schema_after") or []}
        origins[node_id] = {key: values for key, values in merged.items() if key in after}
        if str(contract.get("operation") or "") != "join" or not collisions:
            continue
        replacement = re.search(
            r"\b(?P<column>[A-Za-z_][A-Za-z0-9_.]*)\s+(?:code\s+)?columns?\s+from\s+"
            r"(?:the\s+)?(?:result\s+of\s+)?rule\s*(?P<rule>\d+)\b[^.\n]{0,160}\breplaces?\b",
            str(node.get("source_text") or ""),
            re.IGNORECASE,
        )
        replacement_column = replacement.group("column").casefold() if replacement else ""
        replacement_source = f"rule_{replacement.group('rule')}" if replacement else ""
        bindings: list[dict[str, Any]] = []
        for key in sorted(collisions):
            candidates = merged.get(key) or []
            if len(candidates) < 2:
                continue
            explicit_candidates = (
                (origins.get(replacement_source) or {}).get(key) or []
                if key == replacement_column
                else []
            )
            recommended = max(explicit_candidates or candidates, key=_candidate_rank)
            selection_basis = (
                "explicit public replacement source"
                if explicit_candidates
                else "public profile only: fewer null/blank/trim/casefold risks, then broader non-null coverage"
            )
            bindings.append(
                {
                    "semantic_column": next(
                        (item for item in contract.get("ordered_schema_after") or [] if str(item).casefold() == key),
                        key,
                    ),
                    "candidates": candidates,
                    "recommended_canonical_source": {
                        "input": recommended.get("input"),
                        "column": recommended.get("column"),
                    },
                    "selection_basis": selection_basis,
                }
            )
        if bindings:
            contract["overlap_resolution_contract"] = {
                "bindings": bindings,
                "preserve_both_until_public_resolution": True,
                "prohibit_silent_left_bias": True,
                "priority": "explicit public replacement > public quality evidence > stable current-result fallback",
            }


def _ordered_intersection(values: list[str], available: list[str]) -> list[str]:
    by_name = {item.casefold(): item for item in available}
    return [by_name[item.casefold()] for item in values if item.casefold() in by_name]


def _semantic_tokens(value: str, *, projection_label: bool) -> list[str]:
    separated = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", str(value or ""))
    raw = re.findall(r"[A-Za-z0-9]+", separated.replace("_", " ").replace("-", " ").casefold())
    tokens = [_TOKEN_ALIASES.get(item, item) for item in raw if item not in _LABEL_NOISE]
    if projection_label and "identifier" in tokens:
        return ["identifier"]
    if projection_label and len(tokens) > 1 and tokens[-1] == "code":
        return tokens[:-1]
    return tokens


def _projection_binding_score(label: str, column: str) -> tuple[float, int]:
    label_tokens = _semantic_tokens(label, projection_label=True)
    column_tokens = _semantic_tokens(column, projection_label=False)
    if not label_tokens or not column_tokens:
        return 0.0, 0
    label_set = set(label_tokens)
    column_set = set(column_tokens)
    overlap = label_set.intersection(column_set)
    if not overlap:
        return 0.0, 0
    if label_tokens == column_tokens:
        return 4.0, len(overlap)
    if label_set == column_set:
        return 3.8, len(overlap)
    if column_set.issubset(label_set):
        return 3.0 + len(overlap) / max(10, len(label_set) * 10), len(overlap)
    if label_set.issubset(column_set):
        return 2.5 + len(overlap) / max(10, len(column_set) * 10), len(overlap)
    coverage = len(overlap) / max(len(label_set), len(column_set))
    return (2.0 * coverage if coverage >= 0.6 else 0.0), len(overlap)


def _bind_projection_labels(
    labels: list[str],
    available: list[str],
) -> tuple[list[str], list[dict[str, Any]], list[str]]:
    bound: list[str] = []
    bindings: list[dict[str, Any]] = []
    unresolved: list[str] = []
    for label in labels:
        ranked: list[tuple[float, int, int, str]] = []
        for position, column in enumerate(available):
            score, overlap = _projection_binding_score(label, column)
            if score > 0:
                ranked.append((score, overlap, -position, column))
        ranked.sort(reverse=True)
        if not ranked or ranked[0][0] < 2.5:
            unresolved.append(label)
            continue
        top = ranked[0]
        tied = [item for item in ranked if item[:2] == top[:2]]
        chosen = max(tied, key=lambda item: item[2])[3]
        if chosen.casefold() not in {item.casefold() for item in bound}:
            bound.append(chosen)
        bindings.append(
            {
                "public_label": label,
                "bound_column": chosen,
                "score": round(float(top[0]), 4),
                "source": "public_current_schema_semantic_binding",
            }
        )
    return bound, bindings, unresolved


def _current_dependency(node: dict[str, Any], states: dict[str, list[str]]) -> str:
    dependencies = [str(item).casefold() for item in node.get("dependencies") or []]
    rule_dependencies = [item for item in dependencies if item.startswith("rule_") and item in states]
    source = str(node.get("source_text") or "")
    explicit = re.search(
        r"(?:retain|preserve|keep)(?:ing)?\s+all\s+(?:rows|records|columns)\s+from\s+(?:the\s+)?"
        r"(?:(?:result\s+of\s+)?rule\s*(\d+)|rule\s*(\d+)\s+result)",
        source,
        re.IGNORECASE,
    )
    if explicit:
        candidate = f"rule_{explicit.group(1) or explicit.group(2)}"
        if candidate in rule_dependencies:
            return candidate
    replacement_target = re.search(
        r"from\s+(?:the\s+)?(?:result\s+of\s+)?rule\s*\d+[^.\n]{0,180}\breplaces?\b"
        r"[^.\n]{0,180}\b(?:in|from)\s+(?:the\s+)?(?:result\s+of\s+)?rule\s*(\d+)",
        source,
        re.IGNORECASE,
    )
    if replacement_target:
        candidate = f"rule_{replacement_target.group(1)}"
        if candidate in rule_dependencies:
            return candidate
    if rule_dependencies:
        return rule_dependencies[0]
    # Mapping/lookup rules commonly mention the small rule table first and the
    # table being transformed later: "according to ... in input2, convert the
    # gender column values in input1". Bind the explicit transformation target
    # as current state instead of treating dependency order as data-flow order.
    target_inputs = []
    for match in re.finditer(
        r"\b(?:fields?|columns?|values?|rows?|records?)\b[^.\n]{0,80}?"
        r"\b(?:in|of|from|on)\s+(?:the\s+)?input\s*(\d+)\b",
        source,
        re.IGNORECASE,
    ):
        candidate = f"input{match.group(1)}"
        if candidate in dependencies and candidate in states:
            target_inputs.append(candidate)
    if target_inputs:
        return target_inputs[-1]
    return next((item for item in dependencies if item in states), "")


def _explicit_payload_columns(node: dict[str, Any], side_columns: list[str]) -> list[str]:
    source = str(node.get("source_text") or "")
    segments: list[str] = []
    for pattern in (
        r"\badd\s+(?P<body>[^.\n]{1,180}?)\s+columns?\s+from\b",
        r"\badd\s+(?P<body>[^.\n]{1,180}?)\s+columns?\s+(?:to|into)\b",
        r"\bretain\s+all\s+columns\s+from\s+[^.\n]{1,120}?\s+and\s+(?:the\s+)?(?P<body>[^.\n]{1,160}?)\s+columns?\s+from\b",
        r"\bretain\s+all\s+columns\s+from\s+[^.\n]{1,120}?\s+and\s+(?:the\s+)?(?P<body>[A-Za-z_][A-Za-z0-9_.]*)\s+columns?\b",
    ):
        segments.extend(match.group("body") for match in re.finditer(pattern, source, re.IGNORECASE))
    if not segments:
        return []
    payload: list[str] = []
    for segment in segments:
        payload.extend(_ordered_intersection(side_columns, [segment]))
        for column in side_columns:
            if re.search(rf"(?<![A-Za-z0-9_]){re.escape(column)}(?![A-Za-z0-9_])", segment, re.IGNORECASE):
                payload.append(column)
    return _dedupe(payload)


def _pivot_schema(node: dict[str, Any], before: list[str]) -> tuple[list[str], dict[str, Any]]:
    source = str(node.get("source_text") or "")
    row_match = re.search(
        r"\b([A-Za-z_][A-Za-z0-9_.]*)\s+as\s+(?:the\s+)?row\s+(?:index|dimension)",
        source,
        re.IGNORECASE,
    )
    column_match = re.search(
        r"\b([A-Za-z_][A-Za-z0-9_.]*)\s+as\s+(?:the\s+)?column\s+(?:index|dimension)",
        source,
        re.IGNORECASE,
    )
    row_key = row_match.group(1) if row_match else next(iter(_ordered_intersection(node.get("columns_read") or [], before)), "")
    axis = column_match.group(1) if column_match else "dynamic_category"
    schema = [row_key, f"<dynamic:{axis}>"] if row_key else [f"<dynamic:{axis}>"]
    return schema, {
        "row_index": row_key,
        "column_index": axis,
        "dynamic_columns_from_current_rows": True,
        "side_input_is_not_a_whitelist_without_explicit_filter": True,
    }


def _aggregate_schema(node: dict[str, Any], before: list[str]) -> list[str]:
    parameters = node.get("parameters") if isinstance(node.get("parameters"), dict) else {}
    aggregate = parameters.get("aggregate") if isinstance(parameters.get("aggregate"), dict) else {}
    declared = [str(item) for item in aggregate.get("declared_output_columns") or []]
    keys = _ordered_intersection([str(item) for item in aggregate.get("group_keys") or []], before)
    representatives = _ordered_intersection(
        [str(item) for item in aggregate.get("representative_columns") or []],
        before,
    )
    if declared:
        return _dedupe(keys + declared + representatives)
    created = [str(item) for item in node.get("columns_created") or []]
    dynamic_numeric = [item for item in before if item.startswith("<dynamic:")]
    if re.search(r"\bsum\s+all\s+numeric\s+columns\b", str(node.get("source_text") or ""), re.IGNORECASE):
        return _dedupe(keys + dynamic_numeric)
    if created:
        return _dedupe(keys + created)
    referenced = _ordered_intersection(
        [str(item) for item in aggregate.get("referenced_columns") or []],
        before,
    )
    key_names = {item.casefold() for item in keys}
    measures = [item for item in referenced if item.casefold() not in key_names]
    return _dedupe(keys + measures + representatives)


def _apply_position_swap(columns: list[str], node: dict[str, Any]) -> list[str]:
    parameters = node.get("parameters") if isinstance(node.get("parameters"), dict) else {}
    positional = parameters.get("positional") if isinstance(parameters.get("positional"), dict) else {}
    indexes = positional.get("implementation_positions_0_based") or []
    if len(indexes) != 2:
        return columns
    left, right = int(indexes[0]), int(indexes[1])
    if left < 0 or right < 0 or left >= len(columns) or right >= len(columns):
        return columns
    result = list(columns)
    result[left], result[right] = result[right], result[left]
    return result


def _forward_schema(
    node: dict[str, Any],
    *,
    states: dict[str, list[str]],
) -> tuple[list[str], dict[str, Any]]:
    node_id = str(node.get("node_id") or "").casefold()
    current = _current_dependency(node, states)
    dependencies = [str(item).casefold() for item in node.get("dependencies") or [] if str(item).casefold() in states]
    if not current and dependencies:
        current = dependencies[0]
    sides = [item for item in dependencies if item != current]
    before = list(states.get(current) or [])
    operation = str(node.get("primary_operation") or "transform")
    created = [str(item) for item in node.get("columns_created") or []]
    removed = {str(item).casefold() for item in node.get("columns_removed") or []}
    details: dict[str, Any] = {
        "node_id": node_id,
        "current_input": current,
        "side_inputs": sides,
        "ordered_schema_before": before,
        "operation": operation,
    }

    if operation == "aggregate":
        if sides and re.search(
            r"\b(?:detail|original|source)\s+(?:records?|rows?)\b",
            str(node.get("source_text") or ""),
            re.IGNORECASE,
        ):
            detail_columns = _dedupe([column for dependency in sides for column in states.get(dependency, [])])
            before = _dedupe(before + detail_columns)
            details["ordered_schema_before"] = before
            details["detail_side_inputs"] = sides
        after = _aggregate_schema(node, before)
        details["grain_transition"] = "detail_to_group"
    elif operation == "pivot":
        after, pivot = _pivot_schema(node, before)
        details["pivot_contract"] = pivot
        details["grain_transition"] = "detail_to_pivot"
    elif operation == "join":
        after = list(before)
        side_columns = _dedupe([column for dependency in sides for column in states.get(dependency, [])])
        parameters = node.get("parameters") if isinstance(node.get("parameters"), dict) else {}
        join = parameters.get("join") if isinstance(parameters.get("join"), dict) else {}
        missing_public_keys = [
            str(item)
            for item in join.get("public_left_keys") or []
            if str(item).casefold() not in {column.casefold() for column in after}
        ]
        for column in missing_public_keys:
            after.append(column)
        if missing_public_keys:
            details["derived_join_key_required"] = {
                "columns": missing_public_keys,
                "constraint": "derive or bind these public keys from public source columns before joining; keep their displayed values separate from normalized helpers",
            }
        payload = _explicit_payload_columns(node, side_columns)
        retain_all = bool(join.get("retain_all_columns"))
        if retain_all:
            payload = side_columns
            collision_policy = "preserve_both_with_deterministic_suffixes"
        else:
            collision_policy = "current_result_columns_keep_canonical_names; add_only_explicit_or_novel_right_payload"
            if not payload:
                payload = [column for column in side_columns if column.casefold() not in {item.casefold() for item in before}]
        for column in payload:
            if column.casefold() not in {item.casefold() for item in after}:
                after.append(column)
        rename = re.search(
            r"\b([A-Za-z_][A-Za-z0-9_.]*)\s+columns?\b[^.\n]{0,120}\brenamed?\s+as\s+([A-Za-z_][A-Za-z0-9_.]*)\b",
            str(node.get("source_text") or ""),
            re.IGNORECASE,
        )
        if rename:
            source_name, target_name = rename.group(1), rename.group(2)
            after = [item for item in after if item.casefold() != source_name.casefold()]
            if target_name.casefold() not in {item.casefold() for item in after}:
                after.append(target_name)
            details["payload_rename"] = {"source": source_name, "target": target_name}
        for column in created:
            if column.casefold() not in {item.casefold() for item in after}:
                after.append(column)
        details["join_payload_columns"] = payload
        details["column_collision_policy"] = collision_policy
        details["join_key_contract"] = {
            key: join.get(key)
            for key in ("key_mode", "public_left_keys", "public_right_keys", "row_retention", "entity_resolution_mode")
            if join.get(key) not in (None, "", [])
        }
    elif operation == "append":
        after = list(before)
        for dependency in sides:
            for column in states.get(dependency, []):
                if column.casefold() not in {item.casefold() for item in after}:
                    after.append(column)
        details["append_alignment"] = {
            "canonical_schema_source": current,
            "align_same_semantic_columns_before_concat": True,
            "do_not_create_a_second_key_name_for_appended_rows": True,
        }
    else:
        after = list(before)
        for column in created:
            if column.casefold() not in {item.casefold() for item in after}:
                after.append(column)

    after = [column for column in after if column.casefold() not in removed]
    parameters = node.get("parameters") if isinstance(node.get("parameters"), dict) else {}
    projection = parameters.get("projection") if isinstance(parameters.get("projection"), dict) else {}
    if projection.get("mode") == "explicit_order":
        labels = [str(item) for item in projection.get("requested_labels") or []]
        declared_candidates = [str(item) for item in projection.get("ordered_columns") or []]
        binding_candidates = _dedupe(after + declared_candidates)
        explicit, bindings, unresolved = (
            _bind_projection_labels(labels, binding_candidates) if labels else ([], [], [])
        )
        if not explicit:
            explicit = declared_candidates
        if bindings:
            details["projection_bindings"] = bindings
        if unresolved:
            details["unresolved_projection_labels"] = unresolved
        missing_projection = [item for item in explicit if item.casefold() not in {column.casefold() for column in after}]
        if missing_projection:
            details["required_but_missing_before_projection"] = missing_projection
        after = explicit
    if operation == "reorder_columns":
        after = _apply_position_swap(after, node)
    details["ordered_schema_after"] = after
    if details.get("unresolved_projection_labels"):
        details["schema_status"] = "unresolved"
    else:
        details["schema_status"] = "dynamic" if any(item.startswith("<dynamic:") for item in after) else "resolved"
    return after, details


def _successors(nodes: list[dict[str, Any]]) -> dict[str, list[str]]:
    result: dict[str, list[str]] = {}
    for node in nodes:
        node_id = str(node.get("node_id") or "").casefold()
        for dependency in node.get("dependencies") or []:
            key = str(dependency).casefold()
            if key.startswith("rule_"):
                result.setdefault(key, []).append(node_id)
    return result


def _descendants(node_id: str, successors: dict[str, list[str]]) -> list[str]:
    result: list[str] = []
    queue = list(successors.get(node_id, []))
    while queue:
        candidate = queue.pop(0)
        if candidate in result:
            continue
        result.append(candidate)
        queue.extend(successors.get(candidate, []))
    return result


def _propagate_detail_branches_to_downstream_aggregates(
    *,
    contracts: list[dict[str, Any]],
    nodes: list[dict[str, Any]],
    successors: dict[str, list[str]],
    final_required: set[str],
    ambiguities: list[dict[str, Any]],
    representative_overrides: dict[str, list[str]],
) -> None:
    """Carry public detail fields across an earlier grain reduction.

    A common real workflow computes a summary, enriches its groups, then asks
    for a later summary that also carries representative detail fields.  The
    earlier aggregate must keep a named detail branch; the later aggregate is
    the only safe place to reduce those fields back to the declared grain.
    """

    contracts_by_node = {
        str(item.get("node_id") or "").casefold(): item
        for item in contracts
        if isinstance(item, dict)
    }
    nodes_by_id = {
        str(item.get("node_id") or "").casefold(): item
        for item in nodes
        if isinstance(item, dict)
    }
    for source_id, source_contract in contracts_by_node.items():
        detail_branch = source_contract.get("detail_branch_required")
        if not isinstance(detail_branch, dict):
            continue
        branch_columns = [str(item) for item in detail_branch.get("columns") or []]
        required_branch_columns = [
            item for item in branch_columns if item.casefold() in final_required
        ]
        if not required_branch_columns:
            continue
        for target_id in _descendants(source_id, successors):
            target = nodes_by_id.get(target_id) or {}
            if str(target.get("primary_operation") or "") != "aggregate":
                continue
            target_contract = contracts_by_node.get(target_id) or {}
            target_descendants = _descendants(target_id, successors)
            if any(
                str((nodes_by_id.get(item) or {}).get("primary_operation") or "") == "aggregate"
                for item in target_descendants
            ):
                continue
            target_after = {
                str(item).casefold()
                for item in target_contract.get("ordered_schema_after") or []
            }
            representatives = list(required_branch_columns)
            if not representatives:
                continue
            ordered_after = [str(item) for item in target_contract.get("ordered_schema_after") or []]
            for item in representatives:
                if item.casefold() not in target_after:
                    ordered_after.append(item)
                    target_after.add(item.casefold())
            target_contract["ordered_schema_after"] = ordered_after
            existing = target_contract.get("representative_columns_required")
            existing_columns = (
                [str(item) for item in existing.get("columns") or []]
                if isinstance(existing, dict)
                else []
            )
            target_contract["representative_columns_required"] = {
                "columns": _dedupe(existing_columns + representatives),
                "policy": "stable_first_observed_value_at_the_declared_group_grain_unless_public_text specifies another reducer",
                "must_not_expand_back_to_detail_rows": True,
            }
            representative_overrides[target_id] = _dedupe(
                representative_overrides.get(target_id, []) + representatives
            )
            branch_inputs = target_contract.setdefault("detail_branch_inputs_required", [])
            branch_inputs.append(
                {
                    "from_aggregate": source_id,
                    "from_dependency": detail_branch.get("from_dependency"),
                    "columns": representatives,
                    "lowering": (
                        "carry the preserved detail branch through public group keys, then reduce these fields "
                        "with stable first-observed semantics in this aggregate"
                    ),
                }
            )
            target_contract["detail_branch_inputs_required"] = _dedupe_dicts(branch_inputs)
            ambiguity = {
                "node_id": target_id,
                "kind": "representative_fields_from_preserved_detail_branch",
                "columns": representatives,
                "source_aggregate": source_id,
                "resolution": "stable_representative_at_downstream_group_grain",
            }
            if ambiguity not in ambiguities:
                ambiguities.append(ambiguity)


def _dedupe_dicts(values: list[dict[str, Any]]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    seen: set[tuple[str, tuple[str, ...]]] = set()
    for value in values:
        marker = (
            str(value.get("from_aggregate") or "").casefold(),
            tuple(str(item).casefold() for item in value.get("columns") or []),
        )
        if marker in seen:
            continue
        seen.add(marker)
        result.append(value)
    return result


def _reaches_final_as_current(
    node_id: str,
    *,
    final_node_id: str,
    successors: dict[str, list[str]],
    contracts_by_node: dict[str, dict[str, Any]],
) -> bool:
    queue = [node_id]
    visited: set[str] = set()
    while queue:
        current = queue.pop(0)
        if current == final_node_id:
            return True
        if current in visited:
            continue
        visited.add(current)
        for successor in successors.get(current, []):
            contract = contracts_by_node.get(successor) or {}
            if str(contract.get("current_input") or "").casefold() == current:
                queue.append(successor)
    return False


def build_schema_plan(
    *,
    data_profiling: dict[str, Any] | None,
    tabular_ir: dict[str, Any],
) -> dict[str, Any]:
    states = _profile_schemas(data_profiling)
    nodes = [item for item in tabular_ir.get("nodes") or [] if isinstance(item, dict)]
    contracts: list[dict[str, Any]] = []
    by_node: dict[str, dict[str, Any]] = {}
    for node in nodes:
        after, contract = _forward_schema(node, states=states)
        node_id = str(node.get("node_id") or "").casefold()
        states[node_id] = after
        contracts.append(contract)
        by_node[node_id] = contract

    successors = _successors(nodes)
    node_map = {str(node.get("node_id") or "").casefold(): node for node in nodes}
    final_schema = contracts[-1].get("ordered_schema_after", []) if contracts else []
    final_required = {str(item).casefold() for item in final_schema if not str(item).startswith("<dynamic:")}
    ambiguities: list[dict[str, Any]] = []
    representative_overrides: dict[str, list[str]] = {}
    for node in nodes:
        if str(node.get("primary_operation") or "") != "aggregate":
            continue
        node_id = str(node.get("node_id") or "").casefold()
        contract = by_node[node_id]
        before = [str(item) for item in contract.get("ordered_schema_before") or []]
        after = [str(item) for item in contract.get("ordered_schema_after") or []]
        before_by_name = {item.casefold(): item for item in before}
        after_names = {item.casefold() for item in after}
        descendants = _descendants(node_id, successors)
        downstream_reads: set[str] = set()
        downstream_aggregate_reads: set[str] = set()
        for descendant in descendants:
            target = node_map.get(descendant) or {}
            reads = {str(item).casefold() for item in target.get("columns_read") or []}
            downstream_reads.update(reads)
            if target.get("primary_operation") == "aggregate":
                downstream_aggregate_reads.update(reads)
        side_boundary_allowed: set[str] = set()
        for successor in successors.get(node_id, []):
            successor_contract = by_node.get(successor) or {}
            if node_id not in {str(item).casefold() for item in successor_contract.get("side_inputs") or []}:
                continue
            side_boundary_allowed.update(
                str(item).casefold() for item in successor_contract.get("join_payload_columns") or []
            )
            successor_node = node_map.get(successor) or {}
            parameters = successor_node.get("parameters") if isinstance(successor_node.get("parameters"), dict) else {}
            join = parameters.get("join") if isinstance(parameters.get("join"), dict) else {}
            side_boundary_allowed.update(str(item).casefold() for item in join.get("public_right_keys") or [])
        if side_boundary_allowed:
            downstream_reads.intersection_update(side_boundary_allowed)
            downstream_aggregate_reads.intersection_update(side_boundary_allowed)
        final_node_id = str(nodes[-1].get("node_id") or "").casefold() if nodes else ""
        reaches_final = _reaches_final_as_current(
            node_id,
            final_node_id=final_node_id,
            successors=successors,
            contracts_by_node=by_node,
        )
        missing = (downstream_reads | (final_required if reaches_final else set())) - after_names
        branch_measures = sorted(
            before_by_name[item]
            for item in missing.intersection(downstream_aggregate_reads)
            if item in before_by_name
        )
        representative = sorted(
            before_by_name[item]
            for item in missing - {item.casefold() for item in branch_measures}
            if item in before_by_name
        )
        if branch_measures:
            contract["detail_branch_required"] = {
                "from_dependency": contract.get("current_input"),
                "columns": branch_measures,
                "reason": "a later aggregate consumes measures removed by this earlier grain reduction",
                "lowering": "preserve a named detail branch and join the earlier summary back only at its public group key",
            }
            ambiguities.append(
                {
                    "node_id": node_id,
                    "kind": "downstream_measure_after_grain_reduction",
                    "columns": branch_measures,
                    "resolution": "detail_branch_required",
                }
            )
        if representative:
            contract["representative_columns_required"] = {
                "columns": representative,
                "policy": "stable_first_observed_value_at_the_declared_group_grain_unless_public_text specifies another reducer",
                "must_not_expand_back_to_detail_rows": True,
            }
            if not descendants or all(node_map.get(item, {}).get("primary_operation") in {"sort", "project", "reorder_columns"} for item in descendants):
                representative_overrides[node_id] = representative
        has_nonterminal_consumer = any(
            node_map.get(item, {}).get("primary_operation") not in {"sort", "project", "reorder_columns"}
            for item in descendants
        )
        if branch_measures or (representative and has_nonterminal_consumer):
            branch_columns = _dedupe(branch_measures + representative)
            contract["detail_branch_required"] = {
                "from_dependency": contract.get("current_input"),
                "columns": branch_columns,
                "reason": "later rules need detail measures or representative fields removed by this grain reduction",
                "lowering": "preserve a named detail branch and join the earlier summary back only at its public group key",
            }

    _propagate_detail_branches_to_downstream_aggregates(
        contracts=contracts,
        nodes=nodes,
        successors=successors,
        final_required=final_required,
        ambiguities=ambiguities,
        representative_overrides=representative_overrides,
    )

    if representative_overrides:
        annotations = {
            str(item.get("node_id") or ""): {
                key: item[key]
                for key in (
                    "detail_branch_required",
                    "representative_columns_required",
                    "detail_branch_inputs_required",
                )
                if key in item
            }
            for item in contracts
        }
        states = _profile_schemas(data_profiling)
        refreshed: list[dict[str, Any]] = []
        for node in nodes:
            after, contract = _forward_schema(node, states=states)
            node_id = str(node.get("node_id") or "").casefold()
            for column in representative_overrides.get(node_id, []):
                if column.casefold() not in {item.casefold() for item in after}:
                    after.append(column)
            contract["ordered_schema_after"] = after
            contract.update(annotations.get(node_id, {}))
            states[node_id] = after
            refreshed.append(contract)
        contracts = refreshed

    _attach_overlap_resolution_contracts(
        nodes=nodes,
        contracts=contracts,
        data_profiling=data_profiling,
    )

    for contract in contracts:
        unresolved_labels = [str(item) for item in contract.get("unresolved_projection_labels") or []]
        if unresolved_labels:
            ambiguities.append(
                {
                    "node_id": contract.get("node_id"),
                    "kind": "unresolved_projection_labels",
                    "labels": unresolved_labels,
                    "resolution": "bind only from the public current schema or report the field unavailable",
                }
            )

    return {
        "schema_version": "dataflow.sdk_ordered_schema_plan.v1",
        "node_contracts": contracts,
        "final_expected_schema": contracts[-1].get("ordered_schema_after", []) if contracts else [],
        "final_schema_status": contracts[-1].get("schema_status", "unresolved") if contracts else "unresolved",
        "ambiguities": ambiguities,
        "policy": {
            "public_schema_only": True,
            "local_retention_does_not_imply_final_retention": True,
            "current_result_columns_keep_canonical_names": True,
            "overlapping_columns_require_public_lineage_resolution": True,
            "grouping_without_reducer_preserves_row_grain": True,
            "aggregate_results_do_not_expand_back_to_detail_rows": True,
        },
    }


def attach_schema_plan(logical_plan: list[dict[str, Any]], schema_plan: dict[str, Any]) -> None:
    by_node = {
        str(item.get("node_id") or ""): item
        for item in schema_plan.get("node_contracts") or []
        if isinstance(item, dict)
    }
    for node in logical_plan:
        contract = by_node.get(str(node.get("node_id") or ""))
        if not contract:
            continue
        node["schema_contract"] = contract
        physical = node.get("physical_plan") if isinstance(node.get("physical_plan"), dict) else {}
        physical["expected_ordered_schema_after"] = contract.get("ordered_schema_after") or []
        if contract.get("overlap_resolution_contract"):
            physical["overlap_resolution_contract"] = contract["overlap_resolution_contract"]
        if contract.get("detail_branch_required"):
            physical["detail_branch_required"] = contract["detail_branch_required"]
        if contract.get("representative_columns_required"):
            physical["representative_columns_required"] = contract["representative_columns_required"]
        if contract.get("detail_branch_inputs_required"):
            physical["detail_branch_inputs_required"] = contract["detail_branch_inputs_required"]
        node["physical_plan"] = physical
