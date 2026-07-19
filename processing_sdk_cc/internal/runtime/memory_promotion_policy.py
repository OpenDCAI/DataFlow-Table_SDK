from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Iterable


DEFAULT_ALLOWED_ACTIONS = ("promote_candidate", "needs_more_evidence")
POLICY_PATH_ENV = "DF_PROCESSING_SDK_MEMORY_PROMOTION_POLICY_PATH"
POLICY_MODE_ENV = "DF_PROCESSING_SDK_MEMORY_PROMOTION_POLICY_MODE"


def load_runtime_promotion_policy() -> dict[str, Any]:
    path = os.getenv(POLICY_PATH_ENV, "").strip()
    mode = os.getenv(POLICY_MODE_ENV, "observe").strip().lower() or "observe"
    if not path:
        return _empty_policy(mode=mode, reason="promotion_policy_path_not_configured")
    policy_path = Path(path)
    if not policy_path.is_file():
        return _empty_policy(
            mode=mode,
            reason="promotion_policy_path_missing",
            path=policy_path,
            configured=True,
            valid=False,
        )
    try:
        payload = json.loads(policy_path.read_text(encoding="utf-8"))
    except Exception as exc:
        return _empty_policy(
            mode=mode,
            reason=f"promotion_policy_unreadable:{exc}",
            path=policy_path,
            configured=True,
            valid=False,
        )
    promotion_policy = payload.get("promotion_policy") if isinstance(payload, dict) else {}
    if not isinstance(promotion_policy, dict):
        promotion_policy = payload if isinstance(payload, dict) else {}
    return {
        "schema_version": "dataflow.sdk_runtime_memory_promotion_policy.v1",
        "configured": True,
        "valid": bool(promotion_policy.get("schema_version") or promotion_policy.get("items")),
        "mode": mode,
        "path": str(policy_path),
        "reason": "loaded",
        "allowed_actions": list(DEFAULT_ALLOWED_ACTIONS),
        "items": dict(promotion_policy.get("items") or {}),
        "action_counts": dict(promotion_policy.get("action_counts") or {}),
    }


def apply_runtime_promotion_policy(
    *,
    skill_context: dict[str, Any],
    lesson_bank_context: dict[str, Any],
    policy: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    runtime_policy = policy or load_runtime_promotion_policy()
    mode = str(runtime_policy.get("mode") or "observe").lower()
    if mode not in {"observe", "enforce"} or runtime_policy.get("configured") is not True:
        return skill_context, lesson_bank_context, _report(runtime_policy, [], [], skipped=True)
    allowed_actions = set(str(item) for item in (runtime_policy.get("allowed_actions") or DEFAULT_ALLOWED_ACTIONS))
    policy_items = runtime_policy.get("items") or {}
    skill_context, skill_decisions = _apply_to_skill_context(
        skill_context=skill_context,
        policy_items=policy_items,
        allowed_actions=allowed_actions,
        enforce=mode == "enforce",
    )
    lesson_bank_context, lesson_decisions = _apply_to_lesson_context(
        lesson_bank_context=lesson_bank_context,
        policy_items=policy_items,
        allowed_actions=allowed_actions,
        enforce=mode == "enforce",
    )
    return skill_context, lesson_bank_context, _report(
        runtime_policy,
        skill_decisions,
        lesson_decisions,
        skipped=False,
    )


def _apply_to_skill_context(
    *,
    skill_context: dict[str, Any],
    policy_items: dict[str, Any],
    allowed_actions: set[str],
    enforce: bool,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    selected = [item for item in skill_context.get("selected_skills", []) if isinstance(item, dict)]
    decisions = [_decision("skill", str(item.get("skill_id") or ""), policy_items, allowed_actions) for item in selected]
    kept_items: list[dict[str, Any]] = []
    for item, decision in zip(selected, decisions):
        annotated = dict(item)
        annotated["promotion_policy_action"] = decision["policy_action"]
        annotated["promotion_policy_allowed"] = decision["allowed"]
        if not enforce or decision["allowed"]:
            kept_items.append(annotated)
    context = dict(skill_context)
    context["selected_skills"] = kept_items
    eligible = [item for item in kept_items if item.get("eligible") is True]
    context["workflow_hooks"] = _dedupe(
        hook for item in eligible for hook in item.get("workflow_hooks", [])
    )
    context["allowed_repair_scopes"] = _dedupe(
        scope for item in eligible for scope in item.get("allowed_repair_scopes", [])
    )
    context["runtime_promotion_policy_mode"] = "enforce" if enforce else "observe"
    return context, decisions


def _apply_to_lesson_context(
    *,
    lesson_bank_context: dict[str, Any],
    policy_items: dict[str, Any],
    allowed_actions: set[str],
    enforce: bool,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    selected = [item for item in lesson_bank_context.get("selected_lessons", []) if isinstance(item, dict)]
    decisions = [_decision("lesson", str(item.get("lesson_id") or ""), policy_items, allowed_actions) for item in selected]
    kept_items: list[dict[str, Any]] = []
    for item, decision in zip(selected, decisions):
        annotated = dict(item)
        annotated["promotion_policy_action"] = decision["policy_action"]
        annotated["promotion_policy_allowed"] = decision["allowed"]
        if not enforce or decision["allowed"]:
            kept_items.append(annotated)
    context = dict(lesson_bank_context)
    context["selected_lessons"] = kept_items
    eligible = [item for item in kept_items if item.get("eligible") is True]
    context["prompt_lessons"] = _dedupe(
        lesson for item in eligible for lesson in item.get("prompt_lessons", [])
    )
    context["preflight_checks"] = _dedupe(
        check for item in eligible for check in item.get("preflight_checks", [])
    )
    context["repair_bias"] = _dedupe(
        bias for item in eligible for bias in item.get("repair_bias", [])
    )
    context["hygiene_rule_codes"] = _dedupe(
        code for item in eligible for code in item.get("hygiene_rule_codes", [])
    )
    context["required_subagents"] = _dedupe(
        subagent for item in eligible for subagent in item.get("required_subagents", [])
    )
    context["runtime_promotion_policy_mode"] = "enforce" if enforce else "observe"
    return context, decisions


def _decision(
    item_type: str,
    item_id: str,
    policy_items: dict[str, Any],
    allowed_actions: set[str],
) -> dict[str, Any]:
    keys = (f"{item_type}:{item_id}", f"replay_{item_type}:{item_id}")
    matched_key = next((key for key in keys if key in policy_items), "")
    payload = policy_items.get(matched_key) if matched_key else {}
    action = str((payload or {}).get("policy_action") or "unobserved")
    return {
        "item_type": item_type,
        "item": item_id,
        "policy_key": matched_key,
        "policy_action": action,
        "allowed": action in allowed_actions,
    }


def _report(
    policy: dict[str, Any],
    skill_decisions: list[dict[str, Any]],
    lesson_decisions: list[dict[str, Any]],
    *,
    skipped: bool,
) -> dict[str, Any]:
    suppressed = [
        item
        for item in [*skill_decisions, *lesson_decisions]
        if not item.get("allowed")
    ]
    return {
        "schema_version": "dataflow.sdk_runtime_memory_promotion_gate.v1",
        "configured": bool(policy.get("configured")),
        "valid": bool(policy.get("valid", True)),
        "skipped": bool(skipped),
        "mode": str(policy.get("mode") or "observe"),
        "path": str(policy.get("path") or ""),
        "reason": str(policy.get("reason") or ""),
        "allowed_actions": list(policy.get("allowed_actions") or DEFAULT_ALLOWED_ACTIONS),
        "skill_decisions": skill_decisions,
        "lesson_decisions": lesson_decisions,
        "suppressed_count": len(suppressed),
        "suppressed_items": suppressed,
        "policy": [
            "observe mode annotates selected memory without changing prompts",
            "enforce mode lets only promoted or evidence-bearing memory enter runtime prompts",
            "unobserved/frozen/tighten/diagnostic-only memory stays inspectable but is suppressed in enforce mode",
        ],
    }


def _empty_policy(
    *,
    mode: str,
    reason: str,
    path: Path | None = None,
    configured: bool = False,
    valid: bool = True,
) -> dict[str, Any]:
    return {
        "schema_version": "dataflow.sdk_runtime_memory_promotion_policy.v1",
        "configured": bool(configured),
        "valid": bool(valid),
        "mode": mode,
        "path": str(path) if path else "",
        "reason": reason,
        "allowed_actions": list(DEFAULT_ALLOWED_ACTIONS),
        "items": {},
        "action_counts": {},
    }


def _dedupe(items: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        text = str(item).strip()
        if not text or text in seen:
            continue
        seen.add(text)
        result.append(text)
    return result
