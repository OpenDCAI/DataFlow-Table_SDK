from __future__ import annotations

from typing import Any

from tableflows.contracts import OutputContract, TaskContract


DEFAULT_HISTORY_RISK = {
    "table.groupby_named_aggregation": ["family_had_cv_c2w_or_low_success"],
    "table.fallback_fill_unknown": ["fallback_semantics_often_incomplete"],
}


def _slot_values(item: dict[str, Any]) -> dict[str, Any]:
    slots = item.get("required_slots")
    return slots if isinstance(slots, dict) else {}


def score_skeleton_item(
    item: dict[str, Any],
    *,
    task_contract: TaskContract,
    output_contract: OutputContract,
    family_history_risk: dict[str, list[str]] | None = None,
) -> dict[str, Any]:
    skeleton_id = str(item.get("skeleton_id") or "")
    slots = _slot_values(item)
    factors: list[str] = []
    score = 0
    family_history_risk = family_history_risk or DEFAULT_HISTORY_RISK

    missing = [field for field in item.get("missing_fields") or [] if field]
    if missing:
        score += 4
        factors.append("missing_required_slots")
    if task_contract.contract_ambiguous:
        score += 2
        factors.append("task_contract_ambiguous")
    if task_contract.schema_link_report and task_contract.schema_link_report.ambiguity_rate > 0.25:
        score += 2
        factors.append("schema_link_ambiguity_high")

    if skeleton_id == "table.left_preserve_join":
        if not slots.get("left_table") or not slots.get("right_table") or not slots.get("left_on") or not slots.get("right_on"):
            score += 4
            factors.append("join_required_slot_missing")
        if slots.get("contract_ambiguous"):
            score += 4
            factors.append("ambiguous_join_key")
        overlap = slots.get("value_overlap_ratio")
        if overlap is not None and float(overlap) < 0.25:
            score += 3
            factors.append("weak_join_key_overlap")
    elif skeleton_id == "table.groupby_named_aggregation":
        if not slots.get("groupby_keys") or not slots.get("aggregations"):
            score += 4
            factors.append("aggregation_grain_missing")
        if slots.get("contract_ambiguous") or slots.get("contract_incomplete"):
            score += 4
            factors.append("ambiguous_groupby_grain")
    elif skeleton_id == "table.numeric_transform_zscore_minmax_ratio":
        if not slots.get("method") or not slots.get("parameters"):
            score += 3
            factors.append("numeric_definition_incomplete")
        if slots.get("contract_ambiguous") or slots.get("contract_incomplete"):
            score += 4
            factors.append("ambiguous_numeric_definition")
    elif skeleton_id == "table.fallback_fill_unknown":
        if not slots.get("target_columns") or slots.get("fallback_value") in (None, ""):
            score += 4
            factors.append("fallback_semantics_incomplete")
    elif skeleton_id == "table.sort_topk_before_projection":
        sort_keys = slots.get("sort_keys") or output_contract.sort_keys or task_contract.sort_rules
        if not sort_keys:
            score += 3
            factors.append("sort_keys_missing")

    for factor in family_history_risk.get(skeleton_id, []):
        score += 1
        factors.append(factor)

    if score >= 5:
        decision = "fallback_to_direct"
    elif score >= 3:
        decision = "block"
    else:
        decision = "use"

    return {
        "skeleton_id": skeleton_id,
        "risk_score": score,
        "risk_factors": sorted(set(factors)),
        "decision": decision,
    }


def score_skeleton_selection(
    selection: dict[str, Any],
    *,
    task_contract: TaskContract,
    output_contract: OutputContract,
    family_history_risk: dict[str, list[str]] | None = None,
    allowed_skeleton_ids: list[str] | None = None,
    high_risk_threshold: int = 5,
) -> dict[str, Any]:
    allowed = set(allowed_skeleton_ids or [])
    decisions = []
    used = []
    blocked = list(selection.get("blocked") or [])
    high_risk_count = 0
    fallback_to_direct = False
    for item in selection.get("selected") or []:
        scored = score_skeleton_item(
            item,
            task_contract=task_contract,
            output_contract=output_contract,
            family_history_risk=family_history_risk,
        )
        if allowed and scored["skeleton_id"] not in allowed:
            scored["decision"] = "fallback_to_direct"
            scored["risk_factors"] = sorted(set(scored["risk_factors"] + ["skeleton_family_not_in_safe_subset"]))
            scored["risk_score"] = max(int(scored["risk_score"]), high_risk_threshold)
        if int(scored["risk_score"]) >= high_risk_threshold:
            high_risk_count += 1
        if scored["decision"] == "use":
            used.append(item)
        else:
            blocked.append(
                {
                    "skeleton_id": scored["skeleton_id"],
                    "reason": "stage7b_skeleton_risk_gate",
                    "risk_score": scored["risk_score"],
                    "risk_factors": scored["risk_factors"],
                    "decision": scored["decision"],
                    "skeleton_blocked": True,
                }
            )
            if scored["decision"] == "fallback_to_direct":
                fallback_to_direct = True
        decisions.append(scored)
    return {
        "selected": used,
        "blocked": blocked,
        "risk_decisions": decisions,
        "skeleton_selected_count": len(used),
        "skeleton_blocked_count": len(blocked),
        "skeleton_slot_missing_count": sum(len(item.get("missing_fields") or []) for item in blocked),
        "high_risk_skeleton_selected_count": high_risk_count,
        "fallback_to_direct": fallback_to_direct,
    }
