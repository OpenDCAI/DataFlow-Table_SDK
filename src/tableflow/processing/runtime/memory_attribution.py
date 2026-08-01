from __future__ import annotations

from typing import Any


def build_runtime_memory_attribution(
    *,
    memory_snapshot: dict[str, Any],
    experience_replay_summary: dict[str, Any],
) -> dict[str, Any]:
    """Build compact run-level memory attribution without prompt/lesson text."""
    component_hashes = memory_snapshot.get("component_hashes") if isinstance(memory_snapshot, dict) else {}
    if not isinstance(component_hashes, dict):
        component_hashes = {}
    summary = experience_replay_summary if isinstance(experience_replay_summary, dict) else {}
    compaction = summary.get("compaction") if isinstance(summary.get("compaction"), dict) else {}
    selected_group_ids = _list(summary.get("selected_group_ids"))
    selected_skill_ids = _list(summary.get("selected_skill_ids"))
    selected_lesson_ids = _list(summary.get("selected_lesson_ids"))
    selected_guardrail_ids = _list(summary.get("selected_guardrail_ids"))
    lesson_recall = summary.get("lesson_recall") if isinstance(summary.get("lesson_recall"), dict) else {}
    return {
        "schema_version": "dataflow.sdk_runtime_memory_attribution.v1",
        "memory_snapshot_hash": str(memory_snapshot.get("combined_hash") or "") if isinstance(memory_snapshot, dict) else "",
        "component_hashes": {
            key: str(component_hashes.get(key) or "")
            for key in (
                "internalized_principles",
                "skill_registry",
                "lesson_bank",
                "lesson_recall",
                "guardrail_catalog",
                "experience_replay",
                "hygiene_memory",
                "reflection_router",
            )
            if component_hashes.get(key)
        },
        "experience_replay_family": str(summary.get("family") or ""),
        "experience_replay_manifest_sha256": str(summary.get("manifest_sha256") or ""),
        "selected_group_ids": selected_group_ids,
        "selected_skill_ids": selected_skill_ids,
        "selected_lesson_ids": selected_lesson_ids,
        "selected_guardrail_ids": selected_guardrail_ids,
        "hygiene_rule_codes": _list(summary.get("hygiene_rule_codes")),
        "required_subagents": _list(summary.get("required_subagents")),
        "allowed_repair_scopes": _list(summary.get("allowed_repair_scopes")),
        "lesson_recall": {
            "operation_family": str(lesson_recall.get("operation_family") or ""),
            "operation_families": _list(lesson_recall.get("operation_families")),
            "observed_problem": str(lesson_recall.get("observed_problem") or ""),
            "candidate_count": int(lesson_recall.get("candidate_count") or 0),
            "eligible_candidate_ids": _list(lesson_recall.get("eligible_candidate_ids")),
            "blocked_candidate_ids": _list(lesson_recall.get("blocked_candidate_ids")),
            "prompt_mode": str(lesson_recall.get("prompt_mode") or ""),
            "decision": str(lesson_recall.get("decision") or ""),
            "apply_now_ids": _list(lesson_recall.get("apply_now_ids")),
            "observe_only_ids": _list(lesson_recall.get("observe_only_ids")),
            "blocked_ids": _list(lesson_recall.get("blocked_ids")),
            "minimal_applicable_lesson_ids": _list(lesson_recall.get("minimal_applicable_lesson_ids")),
        },
        "compaction": {
            "emitted_lesson_count": int(compaction.get("emitted_lesson_count") or 0),
            "emitted_checklist_count": int(compaction.get("emitted_checklist_count") or 0),
            "emitted_repair_bias_count": int(compaction.get("emitted_repair_bias_count") or 0),
            "emitted_total_chars": int(compaction.get("emitted_total_chars") or 0),
        },
        "counts": {
            "selected_group_count": len(selected_group_ids),
            "selected_skill_count": len(selected_skill_ids),
            "selected_lesson_count": len(selected_lesson_ids),
            "selected_guardrail_count": len(selected_guardrail_ids),
        },
        "contains_prompt_or_lesson_text": False,
        "runtime_traceable": bool(memory_snapshot.get("combined_hash") and summary.get("schema_version")),
        "policy": [
            "record ids, counts, scopes, and memory hashes for attribution",
            "do not store prompt text, lesson text, expected values, gold answers, or evaluator output in this attribution block",
            "use this block to compare online attempts under the same memory snapshot and replay configuration",
        ],
    }


def attribution_has_forbidden_payload_text(attribution: dict[str, Any]) -> bool:
    """Conservative schema guard: attribution should contain ids/counts/hashes only."""
    forbidden_keys = {
        "lessons",
        "prompt_lessons",
        "preflight_checklist",
        "repair_bias",
        "expected_values",
        "gold",
        "evaluator",
    }
    return _contains_forbidden_key(attribution, forbidden_keys)


def _contains_forbidden_key(value: Any, forbidden_keys: set[str]) -> bool:
    if isinstance(value, dict):
        for key, child in value.items():
            lowered = str(key).lower()
            if lowered in forbidden_keys:
                return True
            if _contains_forbidden_key(child, forbidden_keys):
                return True
    elif isinstance(value, list):
        return any(_contains_forbidden_key(item, forbidden_keys) for item in value)
    return False


def _list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value] if value.strip() else []
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    return []
