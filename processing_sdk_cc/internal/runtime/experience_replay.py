from __future__ import annotations

import hashlib
import inspect
import json
import os
import re
from pathlib import Path
from typing import Any

from .guardrail_registry import build_compact_guardrail_context
from .internalized_principles import build_internalized_principles_context
from .lesson_bank import build_lesson_bank_context
from .lesson_recall import build_lesson_recall_decision, operation_families_from_failure_families
from .memory_promotion_policy import apply_runtime_promotion_policy
from .skill_registry import build_skill_context


DEFAULT_INITIAL_SKILL_MATCHES = 4
DEFAULT_INITIAL_LESSON_MATCHES = 4
DEFAULT_REPLAY_LESSON_BUDGET = 28
DEFAULT_REPLAY_CHECKLIST_BUDGET = 18
DEFAULT_REPLAY_REPAIR_BIAS_BUDGET = 6
DEFAULT_INITIAL_PROMPT_LESSON_MAX = 2
DEFAULT_INITIAL_PROMPT_LINES_PER_LESSON = 1
DEFAULT_INITIAL_PROMPT_PREFLIGHT_PER_LESSON = 1
DEFAULT_INITIAL_PROMPT_TEXT_CHAR_LIMIT = 240
# Keep the first-pass prose compact, but retain enough metadata candidates to
# cover multiple independent operation families in a rule-dense task. A small
# BM25 budget can otherwise let incidental date/sort wording evict join or
# schema lessons before evidence-gated recall gets a chance to classify them.
DEFAULT_INITIAL_LESSON_CANDIDATE_FLOOR = 4
MEMORY_PROFILE_DEFAULTS = {
    "tiny": {
        "initial_skill_match_budget": 2,
        "initial_lesson_match_budget": 2,
        "lesson_budget": 8,
        "checklist_budget": 6,
        "repair_bias_budget": 3,
    },
    "compact": {
        "initial_skill_match_budget": 3,
        "initial_lesson_match_budget": 3,
        "lesson_budget": 12,
        "checklist_budget": 8,
        "repair_bias_budget": 4,
    },
    "balanced": {
        "initial_skill_match_budget": DEFAULT_INITIAL_SKILL_MATCHES,
        "initial_lesson_match_budget": DEFAULT_INITIAL_LESSON_MATCHES,
        "lesson_budget": DEFAULT_REPLAY_LESSON_BUDGET,
        "checklist_budget": DEFAULT_REPLAY_CHECKLIST_BUDGET,
        "repair_bias_budget": DEFAULT_REPLAY_REPAIR_BIAS_BUDGET,
    },
    "full": {
        "initial_skill_match_budget": 8,
        "initial_lesson_match_budget": 8,
        "lesson_budget": 40,
        "checklist_budget": 28,
        "repair_bias_budget": 10,
    },
}

_TRACKED_REPLAY_ENV_VARS = (
    "DF_PROCESSING_SDK_DISABLE_INTERNALIZED_PRINCIPLES",
    "DF_PROCESSING_SDK_DISABLE_SKILLS",
    "DF_PROCESSING_SDK_DISABLE_LESSON_BANK",
    "DF_PROCESSING_SDK_DISABLE_EXPERIENCE_REPLAY",
    "DF_PROCESSING_SDK_INITIAL_SKILL_MATCHES",
    "DF_PROCESSING_SDK_INITIAL_LESSON_MATCHES",
    "DF_PROCESSING_SDK_INITIAL_LESSON_CANDIDATE_FLOOR",
    "DF_PROCESSING_SDK_INITIAL_LESSON_PROMPT_MODE",
    "DF_PROCESSING_SDK_INITIAL_PROMPT_LESSON_MAX",
    "DF_PROCESSING_SDK_WORKER_LESSON_RESERVED_MATCHES",
    "DF_PROCESSING_SDK_MEMORY_PROFILE",
    "DF_PROCESSING_SDK_REPLAY_LESSON_BUDGET",
    "DF_PROCESSING_SDK_REPLAY_CHECKLIST_BUDGET",
    "DF_PROCESSING_SDK_REPLAY_REPAIR_BIAS_BUDGET",
    "DF_PROCESSING_SDK_MEMORY_PROMOTION_POLICY_PATH",
    "DF_PROCESSING_SDK_MEMORY_PROMOTION_POLICY_MODE",
    "DF_PROCESSING_SDK_INITIAL_LESSON_PROMPTS",
)

_LEGACY_COMPACT_REPLAY_FUNCTIONS = (
    "_looks_like_workbook_task",
    "_control_plan_for_family",
    "_csv_search_route_strategy",
    "_detect_features",
    "_csv_multirule_lessons",
    "_csv_multirule_checklist",
    "_csv_repair_bias",
    "_spreadsheet_lessons",
    "_spreadsheet_checklist",
    "_spreadsheet_repair_bias",
    "_single_table_lessons",
    "_single_table_checklist",
    "_profile_summary",
)

_COMMON_REPLAY_GROUP_IDS = (
    "detect_features",
    "profile_summary",
    "control_plan_for_family",
)

_REPLAY_GROUP_IDS_BY_FAMILY = {
    "spreadsheet_workbook": (
        "looks_like_workbook_task",
        "spreadsheet_lessons",
        "spreadsheet_checklist",
        "spreadsheet_repair_bias",
    ),
    "csv_multirule": (
        "csv_search_route_strategy",
        "csv_multirule_lessons",
        "csv_multirule_checklist",
        "csv_repair_bias",
    ),
    "csv_single_table": (
        "csv_search_route_strategy",
        "single_table_lessons",
        "single_table_checklist",
        "csv_repair_bias",
    ),
}


def build_experience_replay(
    *,
    task_objective: str,
    workspace_manifest: list[dict[str, Any]],
    workbook_task_contract: dict[str, Any],
    data_profiling: dict[str, Any],
    runtime_phase: str = "initial",
    generated_code: str = "",
    execution_error: str = "",
    public_report: str = "",
) -> dict[str, Any]:
    """Select compact public lessons for the current SDK task."""
    task = task_objective or ""
    lowered = task.lower()
    filenames = [str(item.get("local_name") or item.get("name") or item.get("filename") or "") for item in workspace_manifest]
    suffixes = {name.rsplit(".", 1)[-1].lower() for name in filenames if "." in name}
    has_workbook_suffix = bool(suffixes & {"xlsx", "xlsm", "xls"})
    has_explicit_tabular_suffixes = bool(suffixes) and suffixes <= {"csv", "tsv"}
    is_workbook = has_workbook_suffix or (
        not has_explicit_tabular_suffixes and not suffixes and _looks_like_workbook_task(lowered)
    )
    has_numbered_rules = re.search(r"\brule\s+\d+\b", lowered) is not None
    features = _detect_features(lowered)

    lessons: list[str] = []
    checklist: list[str] = []
    repair_bias: list[str] = []

    if is_workbook:
        lessons.extend(_spreadsheet_lessons(features))
        checklist.extend(_spreadsheet_checklist(features))
        repair_bias.extend(_spreadsheet_repair_bias(features))
        family = "spreadsheet_workbook"
    elif has_numbered_rules or len(filenames) > 1:
        lessons.extend(_csv_multirule_lessons(features, task_objective=task_objective))
        checklist.extend(_csv_multirule_checklist(features))
        repair_bias.extend(_csv_repair_bias(features))
        family = "csv_multirule"
    else:
        lessons.extend(_single_table_lessons(features))
        checklist.extend(_single_table_checklist(features))
        repair_bias.extend(_csv_repair_bias(features))
        family = "csv_single_table"

    modality = "xlsx" if is_workbook else "csv"
    phase_name = str(runtime_phase or "").strip().lower()
    if _env_flag("DF_PROCESSING_SDK_DISABLE_EXPERIENCE_REPLAY"):
        return _empty_experience_replay(
            family=family,
            modality=modality,
            detected_features=sorted(features),
        )

    profile_summary = _profile_summary(data_profiling)
    if profile_summary:
        checklist.append(profile_summary)

    public_evidence = _public_evidence(
        features=features,
        filenames=filenames,
        task_objective=task,
        workbook_task_contract=workbook_task_contract,
        data_profiling=data_profiling,
        is_workbook=is_workbook,
    )
    guardrail_context = build_compact_guardrail_context(
        task_objective=task,
        modality=modality,
        public_evidence=public_evidence,
    )
    raw_lesson_bank_context = (
        _empty_lesson_bank_context(modality)
        if _env_flag("DF_PROCESSING_SDK_DISABLE_LESSON_BANK")
        else build_lesson_bank_context(
            task_objective=task,
            modality=modality,
            public_evidence=public_evidence,
            generated_code=generated_code,
            execution_error=execution_error,
            public_report=public_report,
            max_matches=_initial_lesson_candidate_budget(runtime_phase=phase_name),
        )
    )
    lesson_bank_context = _gate_lesson_bank_for_phase(raw_lesson_bank_context, runtime_phase=runtime_phase)
    internalized_principles = (
        _empty_internalized_principles_context(modality)
        if _env_flag("DF_PROCESSING_SDK_DISABLE_INTERNALIZED_PRINCIPLES")
        else build_internalized_principles_context(modality=modality)
    )
    skill_context = (
        _empty_skill_context(modality)
        if _env_flag("DF_PROCESSING_SDK_DISABLE_SKILLS")
        else build_skill_context(
            task_objective=task,
            modality=modality,
            public_evidence=public_evidence,
            failure_families=features,
            max_matches=_profiled_env_int(
                "DF_PROCESSING_SDK_INITIAL_SKILL_MATCHES",
                "initial_skill_match_budget",
            ),
        )
    )
    skill_context, lesson_bank_context, memory_promotion_gate = apply_runtime_promotion_policy(
        skill_context=skill_context,
        lesson_bank_context=lesson_bank_context,
    )
    control_plan = _merge_control_plan_with_lesson_bank(
        _control_plan_for_family(family, features),
        lesson_bank_context,
    )
    control_plan = _merge_control_plan_with_skill_context(control_plan, skill_context)
    lesson_recall_evidence_card = _lesson_recall_evidence_card(
        family=family,
        modality=modality,
        features=features,
        public_evidence=public_evidence,
        lesson_bank_context=lesson_bank_context,
        control_plan=control_plan,
        runtime_phase=runtime_phase,
    )
    lesson_recall_decision = _lesson_recall_decision(
        evidence_card=lesson_recall_evidence_card,
        lesson_bank_context=raw_lesson_bank_context,
        control_plan=control_plan,
        runtime_phase=runtime_phase,
    )
    if phase_name == "initial" and lesson_bank_context.get("prompt_mode") == "minimal_initial":
        lesson_bank_context = _apply_initial_recall_decision_to_lesson_bank_context(
            lesson_bank_context,
            raw_lesson_bank_context,
            lesson_recall_decision,
        )
        control_plan = _merge_control_plan_with_lesson_bank(
            _control_plan_for_family(family, features),
            lesson_bank_context,
        )
        control_plan = _merge_control_plan_with_skill_context(control_plan, skill_context)
        lesson_recall_evidence_card = _lesson_recall_evidence_card(
            family=family,
            modality=modality,
            features=features,
            public_evidence=public_evidence,
            lesson_bank_context=lesson_bank_context,
            control_plan=control_plan,
            runtime_phase=runtime_phase,
        )
        lesson_recall_decision = _lesson_recall_decision(
            evidence_card=lesson_recall_evidence_card,
            lesson_bank_context=lesson_bank_context,
            control_plan=control_plan,
            runtime_phase=runtime_phase,
        )

    lesson_bank_prompt_lessons = list(lesson_bank_context.get("prompt_lessons", []))
    lesson_bank_preflight_checks = list(lesson_bank_context.get("preflight_checks", []))
    lesson_bank_repair_bias = list(lesson_bank_context.get("repair_bias", []))
    if phase_name == "repair":
        lessons = lesson_bank_prompt_lessons + lessons
        checklist = lesson_bank_preflight_checks + checklist
        repair_bias = lesson_bank_repair_bias + repair_bias
    elif lesson_bank_context.get("prompt_mode") == "minimal_initial":
        lessons = lesson_bank_prompt_lessons + lessons
        checklist = lesson_bank_preflight_checks + checklist
    else:
        lessons.extend(lesson_bank_prompt_lessons)
        checklist.extend(lesson_bank_preflight_checks)
        repair_bias.extend(lesson_bank_repair_bias)

    memory_profile = _memory_profile_name()
    lesson_budget = _profiled_env_int("DF_PROCESSING_SDK_REPLAY_LESSON_BUDGET", "lesson_budget")
    checklist_budget = _profiled_env_int("DF_PROCESSING_SDK_REPLAY_CHECKLIST_BUDGET", "checklist_budget")
    repair_bias_budget = _profiled_env_int("DF_PROCESSING_SDK_REPLAY_REPAIR_BIAS_BUDGET", "repair_bias_budget")
    compact_lessons = _dedupe(lessons)[:lesson_budget]
    compact_checklist = _dedupe(checklist)[:checklist_budget]
    compact_repair_bias = _dedupe(repair_bias)[:repair_bias_budget]
    emitted_lesson_chars = _text_char_count(compact_lessons)
    emitted_checklist_chars = _text_char_count(compact_checklist)
    emitted_repair_bias_chars = _text_char_count(compact_repair_bias)
    return {
        "schema_version": "dataflow.sdk_experience_replay.v1",
        "family": family,
        "detected_features": sorted(features),
        "legacy_compact_replay_attribution": _legacy_compact_replay_attribution(family),
        "replay_compaction": {
            "memory_profile": memory_profile,
            "initial_skill_match_budget": _profiled_env_int(
                "DF_PROCESSING_SDK_INITIAL_SKILL_MATCHES",
                "initial_skill_match_budget",
            ),
            "initial_lesson_match_budget": _profiled_env_int(
                "DF_PROCESSING_SDK_INITIAL_LESSON_MATCHES",
                "initial_lesson_match_budget",
            ),
            "lesson_budget": lesson_budget,
            "checklist_budget": checklist_budget,
            "repair_bias_budget": repair_bias_budget,
            "raw_lesson_count": len(_dedupe(lessons)),
            "raw_checklist_count": len(_dedupe(checklist)),
            "raw_repair_bias_count": len(_dedupe(repair_bias)),
            "emitted_lesson_count": len(compact_lessons),
            "emitted_checklist_count": len(compact_checklist),
            "emitted_repair_bias_count": len(compact_repair_bias),
            "emitted_lesson_chars": emitted_lesson_chars,
            "emitted_checklist_chars": emitted_checklist_chars,
            "emitted_repair_bias_chars": emitted_repair_bias_chars,
            "emitted_total_chars": emitted_lesson_chars + emitted_checklist_chars + emitted_repair_bias_chars,
            "policy": "initial replay is compact; failure-specific reflection may retrieve more targeted lessons after public evidence appears",
            "lesson_prompt_mode": lesson_bank_context.get("prompt_mode") or "",
        },
        "internalized_principles": internalized_principles,
        "skill_context": skill_context,
        "memory_promotion_gate": memory_promotion_gate,
        "sdk_control_plan": control_plan,
        "guardrail_context": guardrail_context,
        "lesson_bank_context": lesson_bank_context,
        "lesson_recall_evidence_card": lesson_recall_evidence_card,
        "lesson_recall_decision": lesson_recall_decision,
        "lessons": compact_lessons,
        "preflight_checklist": compact_checklist,
        "repair_bias": compact_repair_bias,
        "forbidden": [
            "do not use gold, evaluator output, hidden answers, or task-id-specific logic",
            "do not copy expected values into code; derive from public inputs or public task text",
            "do not broaden repair when a localized blocker identifies the failure",
        ],
    }


def _empty_experience_replay(*, family: str, modality: str, detected_features: list[str]) -> dict[str, Any]:
    return {
        "schema_version": "dataflow.sdk_experience_replay.v1",
        "family": family,
        "detected_features": detected_features,
        "legacy_compact_replay_attribution": {
            "schema_version": "dataflow.sdk_legacy_compact_replay_attribution.v1",
            "manifest_sha256": experience_replay_manifest()["manifest_sha256"],
            "family": family,
            "selected_group_ids": [],
            "policy": "experience replay disabled by explicit runtime flag",
        },
        "replay_compaction": {
            "memory_profile": "off",
            "initial_skill_match_budget": 0,
            "initial_lesson_match_budget": 0,
            "lesson_budget": 0,
            "checklist_budget": 0,
            "repair_bias_budget": 0,
            "raw_lesson_count": 0,
            "raw_checklist_count": 0,
            "raw_repair_bias_count": 0,
            "emitted_lesson_count": 0,
            "emitted_checklist_count": 0,
            "emitted_repair_bias_count": 0,
            "emitted_lesson_chars": 0,
            "emitted_checklist_chars": 0,
            "emitted_repair_bias_chars": 0,
            "emitted_total_chars": 0,
            "policy": "experience replay disabled by explicit ablation/runtime flag",
            "lesson_prompt_mode": "disabled",
        },
        "internalized_principles": _empty_internalized_principles_context(modality),
        "skill_context": _empty_skill_context(modality),
        "memory_promotion_gate": {"schema_version": "dataflow.sdk_memory_promotion_gate.v1", "mode": "disabled"},
        "sdk_control_plan": {
            "schema_version": "dataflow.sdk_control_plan.v1",
            "required_subagents": [],
            "finalizer_gates": [],
            "repair_scopes": [],
            "runtime_policy": ["experience replay disabled by explicit runtime flag"],
        },
        "guardrail_context": {
            "schema_version": "dataflow.sdk_guardrail_context.v1",
            "selected_guardrails": [],
            "runtime_policy": ["guardrail prompt memory disabled by experience replay off flag"],
        },
        "lesson_bank_context": _empty_lesson_bank_context(modality),
        "lesson_recall_evidence_card": {
            "schema_version": "dataflow.sdk_lesson_recall_evidence_card.v1",
            "operation_family": family,
            "operation_families": [],
            "runtime_phase": "initial",
            "candidate_lesson_ids": [],
        },
        "lesson_recall_decision": {
            "schema_version": "dataflow.sdk_lesson_recall_decision.v1",
            "decision": "memory_disabled",
            "apply_now_ids": [],
            "observe_only_ids": [],
            "blocked_ids": [],
        },
        "lessons": [],
        "preflight_checklist": [],
        "repair_bias": [],
        "forbidden": [
            "do not use gold, evaluator output, hidden answers, or task-id-specific logic",
            "do not copy expected values into code; derive from public inputs or public task text",
        ],
    }


def summarize_experience_replay(replay: dict[str, Any]) -> dict[str, Any]:
    """Return a compact attribution summary without lesson prompt text."""
    replay_compaction = replay.get("replay_compaction") if isinstance(replay, dict) else {}
    attribution = replay.get("legacy_compact_replay_attribution") if isinstance(replay, dict) else {}
    skill_context = replay.get("skill_context") if isinstance(replay, dict) else {}
    lesson_bank_context = replay.get("lesson_bank_context") if isinstance(replay, dict) else {}
    guardrail_context = replay.get("guardrail_context") if isinstance(replay, dict) else {}
    control_plan = replay.get("sdk_control_plan") if isinstance(replay, dict) else {}
    memory_promotion_gate = replay.get("memory_promotion_gate") if isinstance(replay, dict) else {}
    recall_card = replay.get("lesson_recall_evidence_card") if isinstance(replay, dict) else {}
    recall_decision = replay.get("lesson_recall_decision") if isinstance(replay, dict) else {}
    selected_skills = skill_context.get("selected_skills") if isinstance(skill_context, dict) else []
    selected_lessons = lesson_bank_context.get("selected_lessons") if isinstance(lesson_bank_context, dict) else []
    selected_guardrails = guardrail_context.get("selected_lessons") if isinstance(guardrail_context, dict) else []
    return {
        "schema_version": "dataflow.sdk_experience_replay_summary.v1",
        "family": replay.get("family") if isinstance(replay, dict) else "",
        "detected_features": list(replay.get("detected_features") or []) if isinstance(replay, dict) else [],
        "manifest_sha256": attribution.get("manifest_sha256") if isinstance(attribution, dict) else "",
        "selected_group_ids": list(attribution.get("selected_group_ids") or []) if isinstance(attribution, dict) else [],
        "selected_skill_ids": [
            str(item.get("skill_id") or "")
            for item in selected_skills or []
            if isinstance(item, dict) and str(item.get("skill_id") or "").strip()
        ],
        "selected_lesson_ids": [
            str(item.get("lesson_id") or "")
            for item in selected_lessons or []
            if isinstance(item, dict) and str(item.get("lesson_id") or "").strip()
        ],
        "selected_guardrail_ids": [
            str(item.get("lesson_id") or "")
            for item in selected_guardrails or []
            if isinstance(item, dict) and str(item.get("lesson_id") or "").strip()
        ],
        "hygiene_rule_codes": list(lesson_bank_context.get("hygiene_rule_codes") or [])
        if isinstance(lesson_bank_context, dict)
        else [],
        "required_subagents": list(control_plan.get("required_subagents") or []) if isinstance(control_plan, dict) else [],
        "allowed_repair_scopes": list(control_plan.get("allowed_repair_scopes") or [])
        if isinstance(control_plan, dict)
        else [],
        "lesson_recall": {
            "operation_family": recall_card.get("operation_family") if isinstance(recall_card, dict) else "",
            "operation_families": list(recall_card.get("operation_families") or [])
            if isinstance(recall_card, dict)
            else [],
            "observed_problem": recall_card.get("observed_problem") if isinstance(recall_card, dict) else "",
            "candidate_count": int(recall_card.get("candidate_count") or 0)
            if isinstance(recall_card, dict)
            else 0,
            "eligible_candidate_ids": list(recall_card.get("eligible_candidate_ids") or [])
            if isinstance(recall_card, dict)
            else [],
            "blocked_candidate_ids": list(recall_card.get("blocked_candidate_ids") or [])
            if isinstance(recall_card, dict)
            else [],
            "prompt_mode": recall_card.get("prompt_mode") if isinstance(recall_card, dict) else "",
            "decision": recall_decision.get("decision") if isinstance(recall_decision, dict) else "",
            "apply_now_ids": list(recall_decision.get("apply_now_ids") or [])
            if isinstance(recall_decision, dict)
            else [],
            "observe_only_ids": list(recall_decision.get("observe_only_ids") or [])
            if isinstance(recall_decision, dict)
            else [],
            "blocked_ids": list(recall_decision.get("blocked_ids") or [])
            if isinstance(recall_decision, dict)
            else [],
            "minimal_applicable_lesson_ids": list(recall_decision.get("minimal_applicable_lesson_ids") or [])
            if isinstance(recall_decision, dict)
            else [],
        },
        "memory_promotion_gate": {
            "configured": bool(memory_promotion_gate.get("configured")) if isinstance(memory_promotion_gate, dict) else False,
            "mode": memory_promotion_gate.get("mode") if isinstance(memory_promotion_gate, dict) else "",
            "suppressed_count": int(memory_promotion_gate.get("suppressed_count") or 0)
            if isinstance(memory_promotion_gate, dict)
            else 0,
        },
        "compaction": {
            "emitted_lesson_count": int(replay_compaction.get("emitted_lesson_count") or 0)
            if isinstance(replay_compaction, dict)
            else 0,
            "emitted_checklist_count": int(replay_compaction.get("emitted_checklist_count") or 0)
            if isinstance(replay_compaction, dict)
            else 0,
            "emitted_repair_bias_count": int(replay_compaction.get("emitted_repair_bias_count") or 0)
            if isinstance(replay_compaction, dict)
            else 0,
            "emitted_total_chars": int(replay_compaction.get("emitted_total_chars") or 0)
            if isinstance(replay_compaction, dict)
            else 0,
        },
        "policy": "summary is run-level observability only; it excludes full lesson, checklist, and repair text",
    }


def _lesson_recall_evidence_card(
    *,
    family: str,
    modality: str,
    features: set[str],
    public_evidence: set[str],
    lesson_bank_context: dict[str, Any],
    control_plan: dict[str, Any],
    runtime_phase: str,
) -> dict[str, Any]:
    selected_lessons = lesson_bank_context.get("selected_lessons") if isinstance(lesson_bank_context, dict) else []
    candidates: list[dict[str, Any]] = []
    for item in selected_lessons or []:
        if not isinstance(item, dict):
            continue
        lesson_id = str(item.get("lesson_id") or "").strip()
        if not lesson_id:
            continue
        candidates.append(
            {
                "lesson_id": lesson_id,
                "title": str(item.get("title") or ""),
                "eligible": bool(item.get("eligible")),
                "score": item.get("score"),
                "families": list(item.get("families") or []),
                "matched_terms": list(item.get("matched_terms") or []),
                "missing_evidence": list(item.get("missing_evidence") or []),
                "denied_by_terms": list(item.get("denied_by_terms") or []),
                "allowed_mutation_scope": list(item.get("allowed_mutation_scope") or []),
                "hygiene_rule_codes": list(item.get("hygiene_rule_codes") or []),
                "public_report_signals": list(item.get("public_report_signals") or []),
            }
        )
    eligible = [item for item in candidates if item.get("eligible")]
    blocked = [item for item in candidates if not item.get("eligible")]
    operation_family = _operation_family_for_recall(family, features)
    operation_families = _operation_families_for_recall(family, features)
    return {
        "schema_version": "dataflow.sdk_lesson_recall_evidence_card.v1",
        "runtime_phase": str(runtime_phase or "initial"),
        "modality": modality,
        "operation_family": operation_family,
        "operation_families": operation_families,
        "observed_problem": "no_observed_problem" if str(runtime_phase or "initial") == "initial" else "repair_context_observed",
        "public_evidence": sorted(public_evidence),
        "candidate_count": len(candidates),
        "lesson_candidates": candidates[:3],
        # Keep the compact candidate descriptions small, but retain the full
        # bounded id lists so recall and audit can see candidates that ranked
        # below the first three lexical hits.
        "eligible_candidate_ids": [str(item.get("lesson_id")) for item in eligible[:12]],
        "blocked_candidate_ids": [str(item.get("lesson_id")) for item in blocked[:12]],
        "deny_evidence": _dedupe(
            term
            for item in candidates
            for term in item.get("denied_by_terms", [])
        ),
        "missing_evidence": _dedupe(
            term
            for item in candidates
            for term in item.get("missing_evidence", [])
        ),
        "allowed_scope": list(control_plan.get("allowed_repair_scopes") or []),
        "protected_invariants": _protected_invariants_for_recall(modality, features),
        "prompt_mode": lesson_bank_context.get("prompt_mode") if isinstance(lesson_bank_context, dict) else "",
        "precision_policy": [
            "lessons are hypotheses until public evidence and deny gates pass",
            "initial generation may use ids/scopes/hygiene codes but should not receive full lesson text by default",
            "schema/order/cardinality-changing repairs require explicit public contract evidence and postcondition checks",
            "prefer at most three relevant lesson candidates; unrelated lessons should be skipped rather than blended",
        ],
    }


def _lesson_recall_decision(
    *,
    evidence_card: dict[str, Any],
    lesson_bank_context: dict[str, Any],
    control_plan: dict[str, Any],
    runtime_phase: str,
) -> dict[str, Any]:
    selected_lessons = lesson_bank_context.get("selected_lessons") if isinstance(lesson_bank_context, dict) else []
    return build_lesson_recall_decision(
        operation_family=str(evidence_card.get("operation_family") or "other"),
        operation_families=list(evidence_card.get("operation_families") or []),
        observed_problem=str(evidence_card.get("observed_problem") or "no_observed_problem"),
        modality=str(evidence_card.get("modality") or ""),
        public_evidence=set(evidence_card.get("public_evidence") or []),
        lesson_items=[item for item in selected_lessons or [] if isinstance(item, dict)],
        allowed_scope=list(control_plan.get("allowed_repair_scopes") or []),
        protected_invariants=list(evidence_card.get("protected_invariants") or []),
        runtime_phase=runtime_phase,
    )


def _operation_family_for_recall(family: str, features: set[str]) -> str:
    families = _operation_families_for_recall(family, features)
    return families[0] if families else "other"


def _operation_families_for_recall(family: str, features: set[str]) -> list[str]:
    if family == "spreadsheet_workbook":
        if "formula" in features:
            return ["formula"]
        if "style" in features:
            return ["workbook_range"]
        return ["workbook_range"]
    candidates = operation_families_from_failure_families([*features, family])
    return candidates or [family or "other"]


def _protected_invariants_for_recall(modality: str, features: set[str]) -> list[str]:
    invariants = [
        "output artifact exists and is written under output_path_dir",
        "final schema/order follows public task contract",
        "helper columns are removed unless explicitly requested",
    ]
    if "join" in features:
        invariants.append("join cardinality and unmatched-row policy follow public wording")
    if features & {"groupby", "pivot"}:
        invariants.append("row grain and aggregation functions follow public operation lifecycle")
    if "sort" in features:
        invariants.append("sort keys and tie behavior follow public wording")
    if modality == "xlsx":
        invariants.append("workbook writes stay inside public target sheets/ranges")
    return invariants


def _legacy_compact_replay_attribution(family: str) -> dict[str, Any]:
    manifest = experience_replay_manifest()
    selected_group_ids = _dedupe([
        *_COMMON_REPLAY_GROUP_IDS,
        *_REPLAY_GROUP_IDS_BY_FAMILY.get(family, ()),
    ])
    manifest_group_ids = {
        str(item.get("id") or "")
        for item in manifest.get("legacy_compact_replay_groups", [])
        if isinstance(item, dict)
    }
    return {
        "schema_version": "dataflow.sdk_legacy_compact_replay_attribution.v1",
        "manifest_sha256": manifest["manifest_sha256"],
        "selected_group_ids": [
            group_id for group_id in selected_group_ids if group_id in manifest_group_ids
        ],
        "policy": "group ids are task-family attribution only; source hashes live in memory_snapshot/manifests, not prompt text",
    }


def experience_replay_manifest() -> dict[str, Any]:
    """Version the legacy compact replay rules that still live in code."""
    groups: list[dict[str, Any]] = []
    for function_name in _LEGACY_COMPACT_REPLAY_FUNCTIONS:
        function = globals()[function_name]
        source = inspect.getsource(function)
        groups.append(
            {
                "id": function_name.removeprefix("_"),
                "source_sha256": _sha256_text(source),
                "source_line_count": len(source.splitlines()),
            }
        )
    budget_defaults = {
        "initial_skill_match_budget": DEFAULT_INITIAL_SKILL_MATCHES,
        "initial_lesson_match_budget": DEFAULT_INITIAL_LESSON_MATCHES,
        "lesson_budget": DEFAULT_REPLAY_LESSON_BUDGET,
        "checklist_budget": DEFAULT_REPLAY_CHECKLIST_BUDGET,
        "repair_bias_budget": DEFAULT_REPLAY_REPAIR_BIAS_BUDGET,
    }
    identity = {
        "budget_defaults": budget_defaults,
        "groups": groups,
        "tracked_env_vars": list(_TRACKED_REPLAY_ENV_VARS),
    }
    return {
        "schema_version": "dataflow.sdk_experience_replay_manifest.v1",
        "manifest_sha256": _sha256_payload(identity),
        "budget_defaults": budget_defaults,
        "memory_profile_defaults": MEMORY_PROFILE_DEFAULTS,
        "tracked_env_vars": list(_TRACKED_REPLAY_ENV_VARS),
        "legacy_compact_replay_groups": groups,
        "legacy_compact_replay_group_count": len(groups),
        "policy": [
            "legacy compact replay is versioned because it can affect prompt memory before lesson-bank retrieval",
            "these groups must stay modality/family based and must not encode task ids, gold values, or evaluator feedback",
            "new sparse experience should prefer external lesson/skill manifests over adding more hardcoded text here",
        ],
    }


def _env_flag(name: str) -> bool:
    return os.getenv(name, "0").strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int) -> int:
    value = os.getenv(name, "").strip()
    if not value:
        return max(1, int(default))
    try:
        return max(1, int(value))
    except ValueError:
        return max(1, int(default))


def _memory_profile_name() -> str:
    profile = os.getenv("DF_PROCESSING_SDK_MEMORY_PROFILE", "balanced").strip().lower()
    if profile not in MEMORY_PROFILE_DEFAULTS:
        return "balanced"
    return profile


def _initial_lesson_candidate_budget(*, runtime_phase: str) -> int:
    budget = _profiled_env_int(
        "DF_PROCESSING_SDK_INITIAL_LESSON_MATCHES",
        "initial_lesson_match_budget",
    )
    if str(runtime_phase or "").strip().lower() != "initial":
        # Repair/reflection has no first-pass prose budget. Keep the same
        # bounded retrieval pool so a targeted failure lesson is not evicted
        # by a higher-scoring but unrelated operation family.
        floor = _env_int(
            "DF_PROCESSING_SDK_INITIAL_LESSON_CANDIDATE_FLOOR",
            DEFAULT_INITIAL_LESSON_CANDIDATE_FLOOR,
        )
        return max(budget, floor)
    if os.getenv("DF_PROCESSING_SDK_INITIAL_LESSON_MATCHES", "").strip():
        return budget
    floor = _env_int(
        "DF_PROCESSING_SDK_INITIAL_LESSON_CANDIDATE_FLOOR",
        DEFAULT_INITIAL_LESSON_CANDIDATE_FLOOR,
    )
    return max(budget, floor)


def _profiled_env_int(env_name: str, budget_key: str) -> int:
    explicit = os.getenv(env_name, "").strip()
    if explicit:
        return _env_int(env_name, MEMORY_PROFILE_DEFAULTS["balanced"][budget_key])
    return max(1, int(MEMORY_PROFILE_DEFAULTS[_memory_profile_name()][budget_key]))


def _empty_lesson_bank_context(modality: str) -> dict[str, Any]:
    return {
        "schema_version": "dataflow.sdk_lesson_bank_context.v1",
        "modality": modality,
        "selected_lessons": [],
        "prompt_lessons": [],
        "preflight_checks": [],
        "repair_bias": [],
        "hygiene_rule_codes": [],
        "required_subagents": [],
        "runtime_policy": ["lesson bank disabled by ablation flag"],
        "prompt_mode": "disabled",
    }


def _gate_lesson_bank_for_phase(lesson_bank_context: dict[str, Any], *, runtime_phase: str) -> dict[str, Any]:
    """Keep sparse lesson metadata in initial prompts, but defer lesson text.

    Full lesson text is useful after an observed failure, yet it can also perturb
    first-pass generation on tasks the base model already solves. The default is
    therefore evidence-first: expose lesson ids, matched terms, scopes, and
    hygiene codes on the first attempt, while withholding prompt lesson text,
    preflight text, repair bias, and required-subagent pressure until repair or
    an explicit operator override.
    """
    phase = str(runtime_phase or "initial").strip().lower()
    if phase != "initial" or _env_flag("DF_PROCESSING_SDK_INITIAL_LESSON_PROMPTS"):
        gated = dict(lesson_bank_context)
        gated["prompt_mode"] = "full"
        gated["initial_prompt_lesson_packet"] = _initial_prompt_lesson_packet([], mode="full")
        return gated
    mode = _initial_lesson_prompt_mode()
    if mode == "full":
        gated = dict(lesson_bank_context)
        gated["prompt_mode"] = "full"
        gated["initial_prompt_lesson_packet"] = _initial_prompt_lesson_packet([], mode="full")
        return gated
    if mode == "minimal":
        return _minimal_initial_lesson_context(lesson_bank_context)
    gated = dict(lesson_bank_context)
    gated["selected_lessons"] = [_strip_initial_prompt_text(item) for item in gated.get("selected_lessons", [])]
    gated["prompt_lessons"] = []
    gated["preflight_checks"] = []
    gated["repair_bias"] = []
    gated["required_subagents"] = []
    gated["prompt_mode"] = "metadata_only_initial"
    gated["initial_prompt_lesson_packet"] = _initial_prompt_lesson_packet([], mode="metadata_only_initial")
    policy = list(gated.get("runtime_policy") or [])
    policy.append(
        "Initial generation exposes lesson metadata and hygiene codes only; full lesson prompt text is deferred to repair/reflection or explicit override."
    )
    gated["runtime_policy"] = _dedupe([str(item) for item in policy])
    return gated


def _initial_lesson_prompt_mode() -> str:
    mode = os.getenv("DF_PROCESSING_SDK_INITIAL_LESSON_PROMPT_MODE", "minimal").strip().lower()
    if mode in {"0", "off", "false", "metadata", "metadata_only", "metadata-only"}:
        return "metadata_only_initial"
    if mode in {"1", "on", "true", "full"}:
        return "full"
    if mode in {"minimal", "compact", "few"}:
        return "minimal"
    return "minimal"


def _minimal_initial_lesson_context(lesson_bank_context: dict[str, Any]) -> dict[str, Any]:
    gated = dict(lesson_bank_context)
    selected = [item for item in gated.get("selected_lessons", []) if isinstance(item, dict)]
    prompt_items = _select_initial_prompt_lessons(selected)
    prompt_ids = {str(item.get("lesson_id") or "") for item in prompt_items}
    prompt_item_by_id = {str(item.get("lesson_id") or ""): item for item in prompt_items}
    gated["selected_lessons"] = [
        prompt_item_by_id.get(str(item.get("lesson_id") or ""), item)
        if str(item.get("lesson_id") or "") in prompt_ids
        else _strip_initial_prompt_text(item)
        for item in selected
    ]
    gated["prompt_lessons"] = _dedupe(
        lesson
        for item in prompt_items
        for lesson in item.get("prompt_lessons", [])
    )
    gated["preflight_checks"] = _dedupe(
        check
        for item in prompt_items
        for check in item.get("preflight_checks", [])
    )
    gated["repair_bias"] = []
    gated["hygiene_rule_codes"] = _dedupe(
        code
        for item in prompt_items
        for code in item.get("hygiene_rule_codes", [])
    )
    gated["required_subagents"] = _dedupe(
        agent
        for item in prompt_items
        for agent in item.get("required_subagents", [])
    )
    gated["prompt_mode"] = "minimal_initial"
    gated["initial_prompt_lesson_packet"] = _initial_prompt_lesson_packet(prompt_items, mode="minimal_initial")
    policy = list(gated.get("runtime_policy") or [])
    policy.extend(
        [
            "Initial generation receives only the smallest eligible lesson packet, capped by DF_PROCESSING_SDK_INITIAL_PROMPT_LESSON_MAX.",
            "Initial lesson text is for first-pass caution, not broad repair; if evidence is weak, skip it and inspect public files.",
        ]
    )
    gated["runtime_policy"] = _dedupe([str(item) for item in policy])
    return gated


def _apply_initial_recall_decision_to_lesson_bank_context(
    lesson_bank_context: dict[str, Any],
    raw_lesson_bank_context: dict[str, Any],
    lesson_recall_decision: dict[str, Any],
) -> dict[str, Any]:
    """Filter first-pass lesson text through the explicit recall decision.

    The lesson bank matcher intentionally keeps broad metadata candidates so the
    worker UI can audit false negatives. First-pass generation is stricter: a
    lesson's prose enters the prompt only when the self-analysis/recall decision
    selected it as the smallest relevant candidate set.
    """
    gated = dict(lesson_bank_context)
    selected = [item for item in gated.get("selected_lessons", []) if isinstance(item, dict)]
    raw_by_id = {
        str(item.get("lesson_id") or ""): item
        for item in raw_lesson_bank_context.get("selected_lessons", [])
        if isinstance(item, dict) and str(item.get("lesson_id") or "").strip()
    }
    allowed_ids = _dedupe(
        [
            str(item)
            for item in lesson_recall_decision.get("minimal_applicable_lesson_ids", [])
            if str(item).strip()
        ]
    )
    allowed_set = set(allowed_ids)
    prompt_candidates: list[dict[str, Any]] = []
    rewritten_selected: list[dict[str, Any]] = []
    for item in selected:
        lesson_id = str(item.get("lesson_id") or "")
        if lesson_id in allowed_set:
            candidate = _rehydrate_initial_prompt_item(item, raw_by_id.get(lesson_id))
            if _initial_prompt_item_is_safe(candidate):
                prompt_candidates.append(candidate)
                rewritten_selected.append(candidate)
                continue
        rewritten_selected.append(_strip_initial_prompt_text(item))

    prompt_items = _select_initial_prompt_lessons(prompt_candidates)
    prompt_ids = {str(item.get("lesson_id") or "") for item in prompt_items}
    prompt_item_by_id = {str(item.get("lesson_id") or ""): item for item in prompt_items}
    gated["selected_lessons"] = [
        prompt_item_by_id.get(str(item.get("lesson_id") or ""), item)
        if str(item.get("lesson_id") or "") in prompt_ids
        else _strip_initial_prompt_text(item)
        for item in rewritten_selected
    ]
    gated["prompt_lessons"] = _dedupe(
        lesson
        for item in prompt_items
        for lesson in item.get("prompt_lessons", [])
    )
    gated["preflight_checks"] = _dedupe(
        check
        for item in prompt_items
        for check in item.get("preflight_checks", [])
    )
    gated["repair_bias"] = []
    # Scope metadata is a safety boundary, not lesson prose. Preserve it for
    # every eligible candidate that remains visible, including observe-only
    # candidates, so a later repair can stay bounded without applying the
    # candidate's instructions during initial generation.
    eligible_scope_items = [
        item
        for item in rewritten_selected
        if bool(item.get("eligible"))
        and not item.get("missing_evidence")
        and not item.get("denied_by_terms")
    ]
    gated["allowed_mutation_scopes"] = _dedupe(
        scope
        for item in eligible_scope_items
        for scope in item.get("allowed_mutation_scope", [])
    )
    gated["hygiene_rule_codes"] = _dedupe(
        code
        for item in prompt_items
        for code in item.get("hygiene_rule_codes", [])
    )
    gated["required_subagents"] = _dedupe(
        agent
        for item in prompt_items
        for agent in item.get("required_subagents", [])
    )
    gated["initial_prompt_lesson_packet"] = _initial_prompt_lesson_packet(prompt_items, mode="minimal_initial")
    gated["initial_prompt_lesson_selection_gate"] = {
        "schema_version": "dataflow.sdk_initial_prompt_lesson_selection_gate.v1",
        "source": "lesson_recall_decision",
        "decision": str(lesson_recall_decision.get("decision") or ""),
        "allowed_lesson_ids": allowed_ids,
        "selected_lesson_ids": [str(item.get("lesson_id") or "") for item in prompt_items],
        "blocked_lesson_ids": list(lesson_recall_decision.get("blocked_ids") or []),
        "policy": [
            "Raw lexical lesson matches are audit candidates only.",
            "First-pass prompt lesson text must pass recall-decision family/scope/evidence gates.",
            "Non-selected candidates remain visible as metadata with prompt text stripped.",
        ],
    }
    policy = list(gated.get("runtime_policy") or [])
    policy.append(
        "Initial lesson prose is filtered by lesson_recall_decision before entering the first generation prompt."
    )
    gated["runtime_policy"] = _dedupe([str(item) for item in policy])
    return gated


def _rehydrate_initial_prompt_item(item: dict[str, Any], raw_item: dict[str, Any] | None) -> dict[str, Any]:
    hydrated = dict(item)
    if isinstance(raw_item, dict):
        for key in ("prompt_lessons", "preflight_checks", "required_subagents"):
            if not hydrated.get(key) and raw_item.get(key):
                hydrated[key] = list(raw_item.get(key) or [])
    hydrated["initial_prompt_text_gated"] = False
    return hydrated


def _initial_prompt_item_is_safe(item: dict[str, Any]) -> bool:
    return (
        bool(item.get("eligible"))
        and not item.get("missing_evidence")
        and not item.get("denied_by_terms")
        and bool(item.get("prompt_lessons"))
    )


def _select_initial_prompt_lessons(selected: list[dict[str, Any]]) -> list[dict[str, Any]]:
    limit = _env_int("DF_PROCESSING_SDK_INITIAL_PROMPT_LESSON_MAX", DEFAULT_INITIAL_PROMPT_LESSON_MAX)
    candidates: list[dict[str, Any]] = []
    for item in selected:
        if not item.get("eligible"):
            continue
        if item.get("missing_evidence") or item.get("denied_by_terms"):
            continue
        if not item.get("prompt_lessons"):
            continue
        candidates.append(_compact_initial_prompt_item(item))
    return candidates[:limit]


def _compact_initial_prompt_item(item: dict[str, Any]) -> dict[str, Any]:
    compact = dict(item)
    lesson_limit = _env_int(
        "DF_PROCESSING_SDK_INITIAL_PROMPT_LINES_PER_LESSON",
        DEFAULT_INITIAL_PROMPT_LINES_PER_LESSON,
    )
    preflight_limit = _env_int(
        "DF_PROCESSING_SDK_INITIAL_PROMPT_PREFLIGHT_PER_LESSON",
        DEFAULT_INITIAL_PROMPT_PREFLIGHT_PER_LESSON,
    )
    char_limit = _env_int(
        "DF_PROCESSING_SDK_INITIAL_PROMPT_TEXT_CHAR_LIMIT",
        DEFAULT_INITIAL_PROMPT_TEXT_CHAR_LIMIT,
    )
    priority = _initial_prompt_priority(item)
    if priority in {"critical", "always"}:
        lesson_limit = max(lesson_limit, 3)
        preflight_limit = max(preflight_limit, 2)
        char_limit = max(char_limit, 360)
    elif priority == "high":
        lesson_limit = max(lesson_limit, 3)
        preflight_limit = max(preflight_limit, 2)
        char_limit = max(char_limit, 320)
    compact["prompt_lessons"] = [
        _truncate_initial_prompt_text(str(text), char_limit)
        for text in list(item.get("prompt_lessons") or [])[: max(0, lesson_limit)]
    ]
    compact["preflight_checks"] = [
        _truncate_initial_prompt_text(str(text), char_limit)
        for text in list(item.get("preflight_checks") or [])[: max(0, preflight_limit)]
    ]
    compact["repair_bias"] = []
    compact["initial_prompt_compacted"] = True
    compact["initial_prompt_compaction_policy"] = {
        "lesson_lines_per_lesson": lesson_limit,
        "preflight_lines_per_lesson": preflight_limit,
        "text_char_limit": char_limit,
    }
    return compact


def _initial_prompt_priority(item: dict[str, Any]) -> str:
    metadata = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
    return str(item.get("initial_prompt_priority") or metadata.get("initial_prompt_priority") or "").strip().lower()


def _truncate_initial_prompt_text(text: str, limit: int) -> str:
    text = " ".join(str(text or "").split())
    if limit <= 0 or len(text) <= limit:
        return text
    return text[: max(0, limit - 1)].rstrip() + "…"


def _initial_prompt_lesson_packet(items: list[dict[str, Any]], *, mode: str) -> dict[str, Any]:
    return {
        "schema_version": "dataflow.sdk_initial_prompt_lesson_packet.v1",
        "mode": mode,
        "max_lesson_count": _env_int("DF_PROCESSING_SDK_INITIAL_PROMPT_LESSON_MAX", DEFAULT_INITIAL_PROMPT_LESSON_MAX),
        "max_prompt_lines_per_lesson": _env_int(
            "DF_PROCESSING_SDK_INITIAL_PROMPT_LINES_PER_LESSON",
            DEFAULT_INITIAL_PROMPT_LINES_PER_LESSON,
        ),
        "max_preflight_lines_per_lesson": _env_int(
            "DF_PROCESSING_SDK_INITIAL_PROMPT_PREFLIGHT_PER_LESSON",
            DEFAULT_INITIAL_PROMPT_PREFLIGHT_PER_LESSON,
        ),
        "max_text_chars": _env_int(
            "DF_PROCESSING_SDK_INITIAL_PROMPT_TEXT_CHAR_LIMIT",
            DEFAULT_INITIAL_PROMPT_TEXT_CHAR_LIMIT,
        ),
        "selected_lesson_ids": [
            str(item.get("lesson_id") or "")
            for item in items
            if str(item.get("lesson_id") or "").strip()
        ],
        "prompt_lesson_count": sum(len(item.get("prompt_lessons") or []) for item in items),
        "policy": [
            "Use these lessons during first-pass code generation only after checking their public evidence.",
            "Use the fewest applicable lessons; do not blend unrelated memories.",
            "If a selected lesson would alter schema, row grain, join cardinality, sort order, or workbook range, include a public self-check.",
        ],
    }


def _strip_initial_prompt_text(item: Any) -> Any:
    if not isinstance(item, dict):
        return item
    stripped = dict(item)
    stripped["prompt_lessons"] = []
    stripped["preflight_checks"] = []
    stripped["repair_bias"] = []
    stripped["initial_prompt_text_gated"] = True
    return stripped


def _empty_internalized_principles_context(modality: str) -> dict[str, Any]:
    return {
        "schema_version": "dataflow.sdk_internalized_principles.v1",
        "modality": modality,
        "principles": [],
        "prompt_hooks": [],
        "runtime_policy": ["internalized principles disabled by ablation flag"],
    }


def _empty_skill_context(modality: str) -> dict[str, Any]:
    return {
        "schema_version": "dataflow.sdk_skill_context.v1",
        "modality": modality,
        "selected_skills": [],
        "workflow_hooks": [],
        "allowed_repair_scopes": [],
        "runtime_policy": ["skills disabled by ablation flag"],
    }


def _merge_control_plan_with_skill_context(
    control_plan: dict[str, Any],
    skill_context: dict[str, Any],
) -> dict[str, Any]:
    merged = dict(control_plan)
    finalizer_gates = [str(item) for item in merged.get("finalizer_gates", [])]
    for hook in skill_context.get("workflow_hooks", [])[:8]:
        finalizer_gates.append(f"skill_check: {hook}")
    if finalizer_gates:
        merged["finalizer_gates"] = _dedupe(finalizer_gates)
    scopes = [str(item) for item in merged.get("allowed_repair_scopes", [])]
    scopes.extend(str(item) for item in skill_context.get("allowed_repair_scopes", []))
    if scopes:
        merged["allowed_repair_scopes"] = _dedupe(scopes)
    return merged


def _merge_control_plan_with_lesson_bank(
    control_plan: dict[str, Any],
    lesson_bank_context: dict[str, Any],
) -> dict[str, Any]:
    merged = dict(control_plan)
    existing = [str(item) for item in merged.get("required_subagents", [])]
    bank_required = [str(item) for item in lesson_bank_context.get("required_subagents", [])]
    if bank_required:
        merged["required_subagents"] = _dedupe(existing + bank_required)
    finalizer_gates = [str(item) for item in merged.get("finalizer_gates", [])]
    for check in lesson_bank_context.get("preflight_checks", [])[:6]:
        finalizer_gates.append(f"lesson_bank_check: {check}")
    if finalizer_gates:
        merged["finalizer_gates"] = _dedupe(finalizer_gates)
    hygiene_codes = lesson_bank_context.get("hygiene_rule_codes", [])
    if hygiene_codes:
        merged["hygiene_rule_codes"] = _dedupe([str(item) for item in hygiene_codes])
    scopes = [str(item) for item in merged.get("allowed_repair_scopes", [])]
    scopes.extend(str(item) for item in lesson_bank_context.get("allowed_mutation_scopes", []))
    if scopes:
        merged["allowed_repair_scopes"] = _dedupe(scopes)
    return merged


def _public_evidence(
    *,
    features: set[str],
    filenames: list[str],
    task_objective: str,
    workbook_task_contract: dict[str, Any],
    data_profiling: dict[str, Any],
    is_workbook: bool,
) -> set[str]:
    evidence: set[str] = set()
    csv_count = sum(1 for name in filenames if name.lower().endswith((".csv", ".tsv")))
    workbook_count = sum(1 for name in filenames if name.lower().endswith((".xlsx", ".xlsm", ".xls")))
    if csv_count >= 1:
        evidence.add("left table")
    if csv_count >= 2:
        evidence.add("right table")
    if csv_count >= 2 and "join" in features:
        evidence.add("candidate join keys")
    if features & {"groupby", "pivot"}:
        evidence.update({"group keys", "aggregation functions"})
    if features & {"sort", "groupby", "pivot", "string", "numeric", "schema_projection"}:
        evidence.add("output schema")
        evidence.add("requested output columns")
    if features & {"string", "string_formatting", "standardization", "mapping", "literal_mapping", "numeric", "fill"}:
        evidence.add("public transform rules")
    if "rule_table" in features and _profile_has_rule_table_schema(data_profiling):
        evidence.add("rule table schema")
    if _unreferenced_input_candidates(task_objective=task_objective, filenames=filenames):
        evidence.add("unreferenced input candidates")
    if is_workbook or workbook_count:
        evidence.update({"target range", "target cell"})
    if _workbook_public_target_ranges(workbook_task_contract):
        evidence.add("target range")
    if features & {"formula", "excel_formula_compat"}:
        evidence.add("formula cells")
    if features & {"date_time"}:
        evidence.update({"date source range", "requested date format"})
    if features & {"workbook_lookup", "lookup"}:
        evidence.update({"lookup table", "criteria cells"})
    if features & {"workbook_count", "groupby"}:
        evidence.update({"criteria column", "value columns"})
    if data_profiling:
        evidence.add("public profile")
    return evidence


def _unreferenced_input_candidates(*, task_objective: str, filenames: list[str]) -> set[str]:
    task = task_objective or ""
    lowered = task.lower()
    if not re.search(r"\binput\s+files?\s*:", lowered) and not re.search(r"\bprocessing\s+rules?\s*:", lowered):
        return set()
    if re.search(
        r"\b(?:merge|combine|use|process)\s+(?:all|every)\s+(?:provided\s+)?input\s+(?:files|tables)\b",
        lowered,
    ):
        return set()
    workspace_inputs = {
        Path(name).name.lower()
        for name in filenames
        if re.fullmatch(r"input\d+\.(?:csv|tsv)", Path(name).name.lower())
    }
    if not workspace_inputs:
        return set()
    rule_text = re.split(r"\bprocessing\s+rules?\s*:", task, flags=re.IGNORECASE)
    public_rules = rule_text[-1] if len(rule_text) > 1 else task
    mentioned = {
        f"input{match.group(1)}.csv"
        for match in re.finditer(r"\binput\s*(\d+)(?:\.csv)?\b", public_rules, flags=re.IGNORECASE)
    }
    return workspace_inputs - mentioned


def _profile_has_rule_table_schema(data_profiling: dict[str, Any]) -> bool:
    """Return true only when the public profile exposes rule-table-like columns.

    This deliberately requires concrete profile evidence, not just task words
    such as "provided in input". The goal is to let first-pass lesson recall
    lock onto public rule tables without treating every multi-input task as a
    rule-table task.
    """

    if not isinstance(data_profiling, dict) or not data_profiling:
        return False
    column_sets = _profile_column_sets(data_profiling)
    if not column_sets:
        return False
    strong_rule_columns = {
        "source_columns",
        "target_column",
        "format_template",
        "column_name",
        "sort_direction",
        "sort_order",
        "operation",
        "rule",
        "rule_id",
        "merge_rule_id",
    }
    for columns in column_sets:
        normalized = {_normalize_profile_column(column) for column in columns}
        if {"source_columns", "target_column"} <= normalized:
            return True
        if {"column_name", "sort_direction"} <= normalized or {"column_name", "sort_order"} <= normalized:
            return True
        if "format_template" in normalized and normalized & {"source_columns", "target_column"}:
            return True
        if len(normalized & strong_rule_columns) >= 3:
            return True
    return False


def _profile_column_sets(value: Any) -> list[list[str]]:
    sets: list[list[str]] = []
    if isinstance(value, dict):
        for key, nested in value.items():
            if str(key).lower() in {"columns", "headers", "field_names", "schema"} and isinstance(nested, list):
                columns = [str(item) for item in nested if isinstance(item, (str, int, float))]
                if columns:
                    sets.append(columns)
            sets.extend(_profile_column_sets(nested))
    elif isinstance(value, list):
        for item in value:
            sets.extend(_profile_column_sets(item))
    return sets


def _normalize_profile_column(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(value).strip().lower()).strip("_")


def _workbook_public_target_ranges(workbook_task_contract: dict[str, Any]) -> list[str]:
    task_contract = workbook_task_contract.get("task_contract")
    if isinstance(task_contract, dict):
        constraints = task_contract.get("excel_range_constraints")
        if isinstance(constraints, dict):
            ranges = constraints.get("public_target_ranges")
            if isinstance(ranges, list):
                return [str(item) for item in ranges]
    constraints = workbook_task_contract.get("excel_range_constraints")
    if isinstance(constraints, dict):
        ranges = constraints.get("public_target_ranges")
        if isinstance(ranges, list):
            return [str(item) for item in ranges]
    return []


def _looks_like_workbook_task(lowered: str) -> bool:
    workbook_terms = [
        r"\bworkbook\b",
        r"\bworksheet\b",
        r"\bsheet\b",
        r"\bsheets\b",
        r"\bcell\b",
        r"\bcells\b",
        r"\bformula\b",
        r"\bformulas\b",
    ]
    return any(re.search(pattern, lowered) for pattern in workbook_terms)


def _control_plan_for_family(family: str, features: set[str]) -> dict[str, Any]:
    if family == "spreadsheet_workbook":
        required = ["workbook_editor", "artifact_finalizer"]
        route = "workbook_formula_value_style_range"
        gates = [
            "choose formula/value/style/range route from public workbook evidence",
            "output exactly one workbook artifact under output_path_dir",
            "do not create CSV/helper artifacts for workbook tasks",
            "bind writes to public target sheets/ranges when target metadata is present",
            "preserve non-target workbook regions unless public task says otherwise",
        ]
        if "formula" in features:
            gates.append("verify formula placement and relative references before final JSON")
        return {
            "route": route,
            "required_subagents": required,
            "finalizer_gates": gates,
        }
    if family == "csv_multirule":
        required = ["csv_rule_binder", "artifact_finalizer"]
        if features & {"join", "string"}:
            required.append("csv_schema_projector")
        if features & {"groupby", "pivot", "sort", "fill", "numeric"}:
            required.append("csv_numeric_order_reviewer")
        return {
            "route": "csv_numbered_rule_ledger",
            "search_route_strategy": _csv_search_route_strategy(features),
            "required_subagents": required,
            "finalizer_gates": [
                "every numbered public rule has one named intermediate rN",
                "every input table used as a merge/payload source is tied to a public rule or requested output column",
                "final projection follows the public column lifecycle, not alphabetical guessing",
                "temporary/helper columns are dropped before writing gt.csv",
                "output exactly gt.csv for CSV tasks",
            ],
        }
    return {
        "route": "csv_direct_transform",
        "search_route_strategy": _csv_search_route_strategy(features),
        "required_subagents": ["artifact_finalizer"],
        "finalizer_gates": [
            "final projection is explicit",
            "temporary/helper columns are dropped before writing",
            "output exactly gt.csv for CSV tasks",
        ],
    }


def _csv_search_route_strategy(features: set[str]) -> dict[str, Any]:
    """Compile the previous public route-search families into compact SDK guidance."""
    route_axes: list[str] = []
    if features & {"join"}:
        route_axes.append("relational_profile_precision")
    if features & {"groupby", "pivot", "numeric", "fill"}:
        route_axes.append("numeric_formula_precision")
    if features & {"string", "schema_projection"}:
        route_axes.append("schema_projection_precision")
    if features & {"sort", "pivot"}:
        route_axes.append("output_reliability_safe")
    if not route_axes:
        route_axes.append("semantic_precision")
    return {
        "source": "distilled_public_route_search",
        "route_axes": route_axes,
        "selection_note": (
            "Use these as fixed workflow emphases inside the SDK route. They are public task "
            "features, not task-id switches or expected-answer shortcuts."
        ),
    }


def _detect_features(lowered: str) -> set[str]:
    groups = {
        "join": ["join", "merge", "match", "lookup", "mapping relationship"],
        "groupby": ["group", "aggregate", "average", "mean", "sum", "count", "median", "min", "max"],
        "pivot": [
            "pivot",
            "wide",
            "column index",
            "row index",
            "into columns",
            "to columns",
            "column dimension",
            "row dimension",
        ],
        "sort": ["sort", "top", "highest", "lowest", "ascending", "descending"],
        "schema_projection": [
            "output",
            "outputs",
            "columns",
            "selected columns",
            "requested columns",
            "final columns",
            "schema",
            "gt.csv",
        ],
        "fill": ["fill", "missing", "null", "nan", "unknown", "fallback"],
        "numeric": [
            "round",
            "decimal",
            "z-score",
            "z score",
            "standardize",
            "normalize",
            "percentage",
            "outlier",
            "outliers",
            "anomalous",
            "anomaly",
            "replace",
            "replacement",
            "median",
            "mean",
        ],
        "string": ["split", "format", "concat", "combine", "uppercase", "lowercase", "delimiter"],
        "date_time": ["date", "datetime", "time", "year", "month"],
        "excel_formula_compat": [
            "ifna",
            "xlookup",
            "filter(",
            "unique(",
            "aggregate",
            "dynamic array",
            "array formula",
            "index(",
            "match(",
        ],
        "workbook_lookup": ["lookup", "index", "match", "return the value", "based on", "matching"],
        "workbook_count": ["count how many", "number of", "countif", "countifs", "operates in", "> 0"],
        "workbook_block_sort": ["block", "blank row", "sort only", "within each block", "separated by"],
        "workbook_word_pair": ["pairs of words", "same length", "non-", "replaced by the same vowel", "do not duplicate word"],
        "workbook_weighted_average": ["weighted average", "sample file", "reference"],
        "fuzzy_key": [
            "ignore case",
            "case differences",
            "leading zeros",
            "ignore spaces",
            "spaces and case",
            "±1",
            "+/-1",
            "error range",
            "format differences",
        ],
        "vertical_concat": [
            "vertically concatenate",
            "vertical concatenate",
            "vertically merge",
            "vertical merge",
            "append new rows",
            "add new rows",
            "add these rows",
            "new row information",
            "new record information",
        ],
        "horizontal_concat": [
            "horizontally concatenate",
            "horizontal concatenate",
            "merge by columns",
            "by index position",
            "index position",
            "column-wise",
            "axis=1",
        ],
        "positional_reorder": [
            "swap the positions",
            "swap positions",
            "1st column",
            "2nd column",
            "3rd column",
            "5th column",
            "8th column",
            "first 10 rows",
            "last 10 rows",
            "first 100 rows",
            "sort column names",
        ],
        "rule_table": [
            "column_order",
            "sort_rules",
            "aggregation rules",
            "error correction rules",
            "column swapping rules",
            "row sorting rules",
            "field list",
            "provided in input",
        ],
        "formula": ["formula", "calculate", "excel function", "dynamic array"],
        "style": ["style", "formatting", "font", "fill color", "border", "number format"],
        "range": ["range", "cell", "row", "column", "sheet"],
    }
    features = set()
    for feature, needles in groups.items():
        if any(needle in lowered for needle in needles):
            features.add(feature)
    return features


def _csv_multirule_lessons(features: set[str], *, task_objective: str = "") -> list[str]:
    task_lower = (task_objective or "").lower()
    lessons = [
        "Build a numbered rule ledger first: r1, r2, ... must each bind to the exact public rule result and grain.",
        "A later reference to 'the result of Rule N' must use that intermediate DataFrame, not the original input.",
        "Create a file-use ledger for every declared input file. Inspect each file enough to decide whether it is used, unused, or ambiguous; do not silently ignore a declared input with key columns overlapping the current result.",
        "File-use ledger entries must justify payload use. Do not merge or project non-key payload columns from an input unless a public rule, requested output column, or explicit merge-all instruction binds that input to the current result.",
        "Track column lifecycle by rule order: current-result columns first, merge payload columns when introduced, later materialized helper fields at the later rule step, then pivot/generated columns.",
        "When a rule says to add a new target column based on a source-table field, explicitly assign or rename the source field to the requested target name before any downstream sort, projection, or formula uses it.",
        "When final instruction says output all columns, it means all columns of the final current result after public transformations, not temporary helper keys.",
        "The final script artifact must be raw executable Python, not a Markdown fenced code block.",
        "When a rule says to convert/map/standardize a field's values, overwrite that public field in the current result unless a separate output column is explicitly named.",
        "If later rules append same-schema rows into a current result whose public fields were already mapped, corrected, formatted, or standardized, treat the appended rows as entering the current-result schema: run the same public transformations on those overwritten fields before concat unless the task explicitly says to append raw literal records.",
        "If the final instruction does not list output columns, infer the final current-result schema from rule lifecycle: deleted columns stay deleted, overwritten columns keep their original position, and newly created columns append at the step where they are created.",
        "When a later public rule fills missing values in payload introduced by an earlier merge, preserve current/left rows in that earlier merge so unmatched rows reach the fill step; use inner semantics only with explicit matched-only/intersection wording.",
        "For split operations, explicit keep/retain/preserve wording keeps the source field; otherwise splitting X into newly named fields replaces X. Preserve surviving source-column order and append the derived fields at the split rule's creation point.",
        "Before writing require_columns or assertions, bind each referenced column to the table where it is public at that step. A later rule can use columns already carried in the current rN result; do not require a newly joined right input to contain those current-result columns.",
        "Reserve hard assertions for execution-critical errors and final artifact invariants; record intermediate entity-resolution row-count assumptions as diagnostics so independent final outputs are not blocked.",
    ]
    if "fill" in features:
        lessons.append("After filling nullable source columns, verify those cleaned columns stay filled after later filters, joins, and final projection; do not let chained pandas inplace operations leave nulls in the final output.")
        lessons.append("When a cleaned nullable string Series is filled from a numeric or mixed-type lookup result, use object dtype for the fill expression so pandas StringArray does not reject non-string mapped values.")
    if "join" in features:
        lessons.extend(
            [
                "Preserve public join cardinality. Do not semi-join, occurrence-pair, deduplicate, or force one-to-one validation unless public wording proves it.",
                "For wording like 'when keys match' or 'matched records', use an inner join by default. Use left join only when the task explicitly says keep unmatched left/current rows and fill new columns.",
                "Before each merge, record left rows, right key uniqueness, expected how, key columns, and whether right payload columns with overlapping names need explicit coalesce/selection.",
                "When public wording says keep all right-side columns except the join key, keep the right key available for pd.merge and let pandas retain one key column; do not drop the join key before calling merge.",
                "When a later rule says to add a named column from a right table to the current result, treat it as current-row payload augmentation: use a left join from the current result unless public text explicitly says keep only matched rows.",
                "When a later merge says retain all columns from the left/current result plus named columns from the right result/table, final output order is the left-result columns followed by exactly those named right payload columns; do not require or output unrequested right-side intermediate summary columns.",
                "For semantic-key merges where public text says names or formats may differ, choose keys by normalized value overlap and meaning, record the key map, and inspect unmatched rates before downstream rules.",
                "When a merge needs temporary normalized/helper keys, exclude those helper keys from the right payload projection; each merge key should appear only once on the right side.",
                "For public keep-all-columns merges with overlapping non-key names, preserve pandas default _x/_y suffixes unless exact suffix names are requested.",
                "For public keep-all-columns merges where matching keys have different public names, preserve the right-side key alias as a normal output column unless the task explicitly says to drop it.",
                "After merging tables with overlapping non-key columns, bind later comparisons to the actual suffixed columns. For tolerance checks such as year_left versus year_right, use year_x/year_y or explicit suffixes; the unsuffixed base column no longer exists.",
                "For multi-branch joins, infer row cardinality only from row-set wording. Retaining all columns controls payload projection and does not imply left or outer preservation; use inner for matched records and outer only when both branches' unmatched rows must survive.",
                "After a keep-all-columns merge creates overlapping metric columns, bind later sort/filter rules to the column variant produced by the referenced current result, not blindly to the leftmost same-named column.",
                "If a rule maps or standardizes a column and a later rule uses that same semantic field as a lookup/default key, use the current transformed field by default. Keep a temporary raw-key copy only when public wording says original/raw value or the public lookup table key domain visibly matches raw values.",
                "If a mapping table first converts a current-result field from source labels to standard codes and a later rule adds another payload field from that same mapping table, join the later payload on the standard-code/target column, not the original source-label column.",
                "If a later rule fills missing values in a column after a merge and the right table also has that column, carry both variants through the merge. Keep the current/left field for an unqualified reference; coalesce from the right only when the public rule explicitly uses the right field as replacement/fill evidence.",
                "After each pandas merge, bind downstream references to the actual resulting column names. One-sided payload columns stay unsuffixed; do not carry ghost suffixes such as _x/_y/_rN across unrelated merge steps.",
            ]
        )
    if "fuzzy_key" in features:
        lessons.append("For public fuzzy-key matching, create explicit normalized helper keys only for the stated tolerance (case, spaces, leading zeros, date/year window, or format), check unmatched rates, merge on helpers, and drop helpers before output.")
        lessons.append("For entity matching with an error range or tolerance, inspect candidate multiplicity per current row. If multiple right-side candidates pass the tolerance, choose the nearest candidate with a deterministic tie-break unless the public task explicitly asks to duplicate all matching pairs.")
        lessons.append("For exact name/string matches that only ignore case and leading/trailing whitespace, trim the final key and casefold it, but do not strip components, collapse internal spaces, or apply broader whitespace normalization unless the public text says to ignore internal spaces.")
    if "groupby" in features:
        lessons.append("When public wording says group by keys while retaining all original columns and does not name aggregate metrics, keep the row population and use key-based ordering/blocking; do not reduce to one row per group with first-value aggregation.")
        lessons.append("Groupby grain is sticky: after a public groupby summary, do not expand back to original rows unless the task says annotate/retain each row. If a later rule maps/transforms a non-key column after the groupby, carry that column through with a stable first-value aggregation and record the dependency.")
        lessons.append("When a later aggregate needs a raw/original value after earlier transforms, create a helper before row-changing operations and carry it through. Never assign an earlier Series to a post-merge/grouped frame by index alignment.")
        lessons.append("For groupby count steps followed by output-all, top-k, or sorting on pre-existing metrics, keep representative context columns with an explicit first/compatible aggregation; do not collapse to only group keys plus count unless the public task says only those columns remain.")
        lessons.append("When a groupby summary is followed by a merge, append-new-rows step, or final 'output all columns', define first/compatible aggregations for descriptor columns that must survive the final schema; do not let identifiers or category-band fields disappear and later reappear as nulls.")
        lessons.append("If two inputs are grouped separately by the same key and the public output has one copy of the metric columns, merge summaries by key and combine same-named metrics row-wise instead of stacking duplicate key rows.")
        lessons.append("For aggregate aliases, prefer public source-column suffix forms such as source_avg over prose-like average_source when the task asks for average/mean of a raw source column and does not explicitly name headers.")
        lessons.append("For public mode aggregations, compute the mode within each current group after the stated filters and cleaning; if multiple modes exist and no tie rule is given, use a deterministic first mode after pandas' mode ordering and preserve the intended dtype/display.")
        lessons.append("When a public groupby count/sum-of-count summary is merged back to a current entity table, unmatched count metric rows mean zero occurrences for that entity; fill named *_count/count metrics with 0 unless the task explicitly says to preserve missing.")
        lessons.append("For public pivot/group summaries, do not force groupby(sort=False) unless the task asks to preserve original/current order; let grouped-key order provide deterministic tie order before explicit public sort/rank steps.")
    if "pivot" in features:
        lessons.append("For count pivots, zero-fill missing cells inside the pivot matrix; preserve all-null right-branch rows after a later left merge. For conditional counts such as success=True, filter/count positive rows before pivot so zero-only column domains are not invented.")
        lessons.append("When a rule transforms a grouping/category field into columns and names a value metric such as count/total/score, keep unrelated aggregate metrics as row attributes; do not turn metric names into rows unless the public task says metrics are the row dimension. Reset index after ordering groups before assigning row-wise pivot values.")
        lessons.append("For pivots after a multi-metric groupby, preserve sibling metrics only when the public final output names them or leaves the row index implicit. An explicit row-index/column-index/value/aggregation contract defines a narrower cross-tab projection.")
    if "fill" in features:
        lessons.append(
            "Compute fill/replacement statistics from the public population exactly as stated. "
            "If the instruction says median/mean of the column, use that full column; exclude abnormal/non-anomalous rows only when the public text explicitly says to."
        )
        lessons.append(
            "For abnormal/invalid/out-of-range replacement, bind the statistic phrase literally: 'median/mean of that column' means the full source column, while 'median/mean of valid/non-anomalous/non-outlier values' means exclude the marked abnormal rows."
        )
        lessons.append("After filling nullable source columns, verify those cleaned columns stay filled after later filters, joins, and final projection; do not let chained pandas inplace operations leave nulls in the final output.")
        lessons.append("When using Series.where to fill cleaned string values from a mapped numeric/mixed Series, cast the cleaned Series to object for that where call.")
    if "numeric" in features:
        lessons.append("Bind numeric conventions explicitly: rounding point, ddof, raw-vs-standardized value, percent scale, and dtype casts.")
        lessons.append("For count-like nonnegative metrics such as *_count used later in pivot/groupby sum, preserve both raw_count and transformed_count aliases; do not aggregate z-scored or min-max values unless the public task explicitly says the final aggregate should use the transformed metric.")
        lessons.append("For public piecewise formulas, implement the formula as deterministic Python over the named input column and apply the requested rounding exactly at the stated step.")
        lessons.append("If the public task says non-numeric values become 0, do not strip percent signs, units, or symbols before numeric conversion unless that conversion is explicitly requested.")
    if "string" in features:
        lessons.append("String split/format operations must be total over blank and single-token values; preserve null when all formatted components are missing.")
        lessons.append("For name split rules, bind columns to the public requested order rather than natural-name intuition. If a task says last_name then first_name, map the first token to last_name and the remaining text to first_name unless public evidence says otherwise.")
        lessons.append("When a rule splits a source column into new columns, keep the source column unless the public task explicitly says delete, drop, or remove it. If deletion is explicit, replace it in-place with the new split columns at the source column position.")
        lessons.append("When a split/delete source field was also used as a semantic merge key, remove equivalent unsplit key aliases from the final projection while keeping the requested derived columns.")
        lessons.append("For public string-format rules such as 'A-B' or 'A/B' applied after appending null rows, apply the formatting rule to every current row unless the task says to keep formatted outputs null; do not silently skip rows with missing components.")
        lessons.append("For public string-format derived fields, check required component null masks before concatenation; do not embed literal nan/None text inside formatted strings.")
        lessons.append("When a public input gives source_columns, target_column, and format_template, reconstruct the target from the original source fields and preserve their visible whitespace.")
        lessons.append("If a source field is split into semantic components and a later rule refers back to the source field's groups, decide whether the public intent now means a derived component group; do not blindly group by the pre-split raw token.")
    if "date_time" in features:
        lessons.append("For date/year/time lifecycle rules, keep typed helper columns for sorting, range math, and year/month/day extraction, but write the public requested display format in the final output.")
        lessons.append("For ambiguous text dates or two-digit years, inspect public examples and use a consistent parser-to-display pipeline; do not hard-code century correction unless the public task specifies it.")
        lessons.append("When a rule splits birth-death years, dates, or datetimes into components, coerce numeric/date helper values explicitly before age/span calculations and keep unknown or living sentinel behavior exactly as stated.")
    if "join" in features or "fill" in features:
        lessons.append("For explicit literal append rows, let pandas concat align the union schema; public literal fields absent from the previous result become new columns with nulls on existing rows.")
    if "join" in features:
        lessons.append("For same-entity matches based on multiple public columns, use the full public composite key; normalize text keys for matching when public inputs contain case variants, but preserve requested display fields.")
        lessons.append("Treat 'matched results' as inner joins unless the task explicitly says to preserve all unmatched left rows. Column-priority wording controls overlapping columns, not row preservation.")
    if "vertical_concat" in features:
        lessons.append("For vertical concat/append of intermediate tables or new-record tables with different schemas, use row-wise concat with union columns in operation order; fill only columns whose public default rule is stated and preserve nulls elsewhere.")
        lessons.append("When appending new rows after earlier mapping, date formatting, numeric formatting, or value-standardization rules, canonicalize same-schema appended rows to the current-result schema before concatenating; do not append raw values into already transformed output columns.")
        lessons.append("When the appended table is described as new record/case information and provides its own fields, preserve those source-provided values by the row identifier; do not run earlier enrichment lookups over the appended rows just to fabricate derived fields absent from that append source.")
        lessons.append("After explicitly adding new records, preserve them through later payload/enrichment merges with the current result as the left side; use matched-only inner semantics only when the later public rule explicitly requests them.")
        lessons.append("For explicitly appended entities, propagate the provided canonical ID into equivalent key-alias columns already established by prior joins; do not fabricate ordinary payload fields or aliases that appear only in later unmatched joins.")
    if (" missing " in f" {task_lower} " or "missing values" in task_lower) and " or " in task_lower:
        lessons.append("When a public rule fills a paired field combination for rows where either member is missing, update both members atomically from the same condition or mapping row; do not mix one existing member with one newly defaulted member.")
    if "horizontal_concat" in features:
        lessons.append("For horizontal concat or index-position merge, align by the current row order after all stated preceding operations, reset indexes on both sides, concat axis=1, and preserve left block columns before right block columns unless the task gives a later reorder.")
    if "positional_reorder" in features:
        lessons.append("For public positional row/column operations, materialize the current row and column order immediately before the operation; use iloc/explicit column-list swaps, then avoid extra sorting or projection until the next public rule requires it.")
    if "rule_table" in features:
        lessons.append("When an auxiliary input table defines column order, sort rules, swap pairs, aggregation fields/functions, or error-correction rules, read that public rule table and preserve its row order instead of guessing or hardcoding the operation.")
    if "sort" in features:
        lessons.append("When the final sort key has duplicate values, use a stable sort and preserve the previous public operation order; do not add secondary alphabetical tie-breakers unless the task says so. If suffixed variants exist, bind sorting to the exact public column name that survives the rule lifecycle.")
        lessons.append("For sequential sort rules like 'sort by A according to a priority table, then on that result sort by B', preserve the prior A/priority grouping order and sort within each group by B unless the task clearly says B becomes the global primary key.")
    return lessons


def _csv_multirule_checklist(features: set[str]) -> list[str]:
    checklist = [
        "Create variables named by rule number (`r1`, `r2`, ...) so code mirrors public rule order.",
        "Record semantic alias bindings for columns whose public names differ across rules before writing transformation code.",
        "Before final projection, bind human-readable field descriptions back to public column identifiers unless the task explicitly asks to rename headers.",
        "Before require_columns checks, record the source of every column used later: original input, carried current-result column, newly introduced right-table payload, or current row order for positional/index operations; reset indexes before horizontal concat.",
        "Before execution, assert the final script starts with Python code/imports and has no Markdown fences.",
        "For append/new-rows rules, first classify the append source: same current-result schema needs a canonicalize_appended_rows helper; new-record/source-provided rows need source-provenance preservation, source-provided values, and should not fabricate fields absent from the append source; do not run earlier enrichment lookups over source-provided new rows unless the task explicitly says to.",
        "For each input file, write the public rule/output column that justifies using its payload columns; shared join keys alone are not enough to leak extra payload columns into gt.csv.",
        "Assert final output filename and projection after all transformations.",
    ]
    if "fill" in features:
        checklist.append("After final projection, assert columns filled by earlier rules no longer contain nulls unless the public output allows nulls.")
        checklist.append("If a StringDtype clean/fill path uses Series.where with mapped numeric/mixed values, cast the cleaned Series to object for the where call.")
    if "join" in features:
        checklist.append("For each join, assert required key columns exist and log/derive expected row-count bounds from public join type.")
        checklist.append("For same-meaning key merges, log the public key map and overlap/unmatched rates after any date/string normalization.")
        checklist.append("Before overwriting mapped/standardized key columns, preserve any raw key needed by later lookup/default rules.")
        checklist.append("Do not include a right-table payload column in merge(on=[...]) if that column is absent from the current left result; merge on the shared key first, then let the right table introduce payload fields.")
        checklist.append("For repeated use of the same mapping table, verify whether the current left key has already been transformed to the lookup target/code domain before joining later payload columns.")
        checklist.append("If a same-entity rule says based on multiple columns, bind every listed key before coding the merge; do not collapse a composite key to the first identifier.")
        checklist.append("Use inner joins for matched-result entity merges unless the public task explicitly says to preserve all left rows; keep-column priority is not a left-join instruction.")
        checklist.append("Do not create scratch merge blocks that pass a DataFrame variable as an unknown merge keyword or assign the current result to None; keep lookup preparation separate from the current-result DataFrame.")
        checklist.append("If a draft merge is commented as invalid and immediately rebuilt, delete the invalid placeholder before final_script so execution reaches the rebuilt implementation.")
        checklist.append("After each merge, assert the actual resulting columns before referencing suffixed names; one-sided payload fields should be referenced by their base names.")
    if "fuzzy_key" in features:
        checklist.append("For fuzzy-key joins, build named normalized helper keys for exactly the public tolerances and assert helper columns are removed before gt.csv.")
    if "groupby" in features:
        checklist.append("For each groupby, assert the output grain is the public group key set and named aggregate columns are adjacent after the keys.")
        checklist.append("Bind aggregate output names to public schema conventions: average of `x` should usually be `x_avg` unless the task explicitly names a different header.")
        checklist.append("If a groupby rule says retain all original columns without naming aggregate metrics, assert row count is unchanged and implement it as grouped ordering/blocking rather than aggregation.")
        checklist.append("If later rules merge, append rows, or output all columns, list descriptor columns that need first/compatible aggregation before coding the groupby.")
        checklist.append("After merging a count summary back into current rows, assert named count metrics have no nulls unless the public task asks for missing counts.")
        checklist.append("For pivot/group summaries without an order-preservation phrase, avoid groupby(sort=False); apply explicit public sort/rank rules after the summary.")
    if "pivot" in features:
        checklist.append("For each pivot, assert pivot source, row index, column index, value column, aggregation function, and generated column names.")
        checklist.append("For a pivot, bind row index, column index, value, and aggregation. Preserve non-pivot metrics only when the public final output explicitly requires them or leaves row attributes implicit.")
    if "sort" in features:
        checklist.append("Apply the final public sort after final projection, using stable sort and all listed sort keys/directions.")
        checklist.append("If a later public rule swaps row positions after sorting, do not apply another global sort after the swap.")
    if "string" in features:
        checklist.append("If a merge/format rule table exists, inspect its format_template and compare a few generated target strings against source field whitespace.")
        checklist.append("For formatted derived strings, assert rows with missing required components become missing output values or an explicitly requested fallback, never literal nan/None text.")
    if "date_time" in features:
        checklist.append("For date/year/time fields, assert parsed helper dtype for calculations/sorts and final display strings for requested output columns.")
    if "vertical_concat" in features:
        checklist.append("For vertical concat/new rows, assert final union columns follow operation order and no generated aggregate columns are silently dropped.")
    if "horizontal_concat" in features:
        checklist.append("For horizontal concat/index-position merge, preserve the current row order, assert both sides have the intended row count, and reset indexes before concatenating columns.")
    if "positional_reorder" in features:
        checklist.append("For positional row/column swaps, snapshot the before/after order and assert the named positions moved exactly as the public rule states.")
    if "rule_table" in features:
        checklist.append("For rule-table-driven operations, log the rule table rows used and assert the implemented columns/sort/aggregation/error-correction match those rows.")
    if "numeric" in features:
        checklist.append("If the task gives a named formula and rounding rule, recompute a boundary-row sample and assert the exact rounded value before finalizing.")
        checklist.append("When non-numeric values map to 0, inspect whether symbols like percent signs should stay non-numeric; only parse them if public text asks for percentage/unit handling.")
    if "fill" in features:
        checklist.append("After final projection, assert columns filled by earlier rules no longer contain nulls unless the public output allows nulls.")
    return checklist


def _csv_repair_bias(features: set[str]) -> list[str]:
    bias = ["If code executes but fails a semantic blocker, patch the smallest rule section or final projection only."]
    if "join" in features:
        bias.append("For MergeError or wrong row count, repair cardinality and key binding before touching later aggregation.")
    if "pivot" in features:
        bias.append("For pivot schema/value errors, repair population, pivot source, and fill timing before broad rewrite.")
    if "numeric" in features:
        bias.append("For near numeric mismatches, inspect formula scale and rounding timing before changing joins.")
    return bias


def _spreadsheet_lessons(features: set[str]) -> list[str]:
    lessons = [
        "First choose a workbook route from public evidence: formula route, value route, style route, range-copy route, or mixed route.",
        "Inspect non-isolated source sheets, used ranges, formulas, merged cells, styles, and the sheet-role isolation report before editing.",
        "Treat answer-like and template/example-like sheets as structural evidence only: use layout, styles, blank targets, formula locations, and literal-free formula shapes, never their values or formulas as a copy source.",
        "Preserve exact public workbook labels and headers from the target/template range, including pluralization, punctuation, casing, and spacing. Do not singularize or rewrite headers just because the prose uses a nearby phrase.",
        "If the instruction asks for a lookup, count, filter result, or extracted list but does not require formulas in the final cells, prefer writing computed values into the target range. Use formulas only when the instruction explicitly asks for formulas or the target template clearly requires formula cells.",
        "Write only the public target region; preserve workbook structure, sheet names, formulas, styles, and unrelated cells.",
        "When the target range includes unused sample/template rows, leave truly unused output cells blank rather than filling totals or helper numeric columns with 0.",
        "When appending rows to an existing workbook table whose first column is an ordinal/index-like field (ITEM, No., ID only if it is visibly sequential), continue the target table sequence instead of copying the source row's ordinal.",
        "When public wording says zero values should display as a dash/hyphen, keep the underlying cell value numeric 0 and use Excel number_format for display; do not write literal '-' into numeric/formula columns.",
        "When public wording says 0s should display as blanks, keep those target cells blank instead of filling missing workbook values with numeric 0.",
        "Save a real output workbook named output.xlsx under output_path_dir and rely on deterministic Excel COM recalculation after finalization when formulas are written.",
    ]
    if "formula" in features:
        lessons.extend(
            [
                "If the task asks for formulas or the target region contains formula patterns, write simple Excel-compatible formulas rather than cached values.",
                "Derive formula references from neighboring/template formulas and target coordinates; keep relative references consistent when filling ranges.",
                "Avoid dynamic-array or newer functions that may be saved as _xlfn/_xludf and fail recalculation in the benchmark environment, such as IFNA, XLOOKUP, FILTER, UNIQUE, and AGGREGATE, unless the public template already uses them successfully. Prefer compatibility patterns such as IF(ISNA(MATCH(...)), fallback, value) or compute values directly.",
            ]
        )
    if "excel_formula_compat" in features:
        lessons.append("Before finalizing workbook formulas, scan generated formulas for _xlfn/_xludf-prone functions and replace them with older INDEX/MATCH/IF/ISNA formulas or deterministic computed values.")
    if "workbook_lookup" in features:
        lessons.append("For workbook lookups, bind every lookup axis from public headers and row labels before coding: target row item, selected column/date/category header, match conditions, fallback string, and whether the requested output is the matched source item or a payload value.")
        lessons.append("Fallback literals in workbook outputs are case-sensitive. Preserve the exact public spelling and capitalization such as NEW vs New, blank vs empty string, and dash vs hyphen display.")
        lessons.append("For workbook interval/range lookups, do not automatically discard source rows with a blank lower or upper bound. Inspect whether the public range table is contiguous and whether blank bounds mean open-ended intervals; use -infinity/+infinity for blank bounds only when public workbook structure, neighboring formulas, or visible examples support it.")
        lessons.append("Excel-style text lookups such as MATCH/VLOOKUP are case-insensitive by default. For workbook lookup tasks, use exact visible values when they match, but fall back to trimmed/casefolded matching when public workbook labels differ only by capitalization, accents, or harmless spacing.")
    if "workbook_count" in features:
        lessons.append("For workbook count tasks over tables, first determine table orientation from headers. Count over the explicitly named table and entity, not over whatever values happen to be near the answer cells.")
        lessons.append("When the task says count countries/items mentioned in Table-1 where an entity has values in Table-2, map the entity and country axes across the two public tables before counting; do not count visible values across the answer row unless that row is proven to be the source table.")
    if "workbook_block_sort" in features:
        lessons.append("For blank-row-separated block sorting, detect each block from nonblank rows, sort entire rows within each block by the evaluated numeric key, preserve exactly one blank separator row, and keep formulas/styles with their moved rows.")
        lessons.append("If a workbook sort key column contains formulas or text-stored formulas, compute or recalculate the key values before sorting. Do not sort by formula strings or treat formula cells as missing numeric keys.")
    if "workbook_word_pair" in features:
        lessons.append("For word-pair pattern tasks, compare original equal-length words position-by-position. Do not sort letters or solve an anagram problem. Non-target letters must match in the same positions, and the changed positions must be exactly the stated replacement rule.")
        lessons.append("For S-to-vowel word-pair tasks, orient output pairs with the S-containing source word first and the vowel-replaced word second, then sort rows case-insensitively by the visible output columns.")
        lessons.append("For workbook word-list tasks, bind the public source dictionary/list range before collecting candidates. Exclude target/output ranges, existing answer columns, sorted-letter helper columns, and previously generated pair columns from the candidate word pool.")
    if "workbook_weighted_average" in features:
        lessons.append("For weighted-average workbook tasks with a sample/reference region, inspect the sample/template orientation and compute each requested row/column separately. Do not write one global weighted-average formula into every target row unless the public template proves the aggregate is shared.")
    if "range" in features:
        lessons.append("Treat answer-region shape as a contract: target cells, header rows, total rows, and spacer columns are different roles.")
    if "style" in features:
        lessons.append("When style is requested or target cells have templates, copy number format, fill, font, alignment, border, and protection from the closest public template.")
    if "fill" in features:
        lessons.append("For workbook blanks/errors, distinguish blank cell, zero, formula empty string, and missing cached formula result.")
    return lessons


def _spreadsheet_checklist(features: set[str]) -> list[str]:
    checklist = [
        "Use openpyxl to inspect workbook metadata and target sheets before writing.",
        "Use the sheet-role report and public task text to bind target range shape; derive target values only from non-isolated source sheets.",
        "Choose value_route vs formula_route explicitly. If formulas are not required, assert target values are concrete cached values, not unsupported formula strings.",
        "After writing, assert target sheet exists and intended cells/ranges were changed.",
        "If target rows are appended and the first target column is sequential, assert the appended ordinal continues from the previous target row.",
        "If zero-as-dash display is requested, assert numeric target cells remain numeric 0 with a dash-displaying number format, not string '-'.",
        "If zero-as-blank display is requested, assert target blanks stay blank and are not created by fillna(0).",
        "Save exactly output.xlsx under output_path_dir for workbook tasks.",
        "Do not delete or recreate sheets unless public task explicitly asks.",
    ]
    if "formula" in features:
        checklist.append("Assert formula cells start with '=' and are placed in the public target cells.")
        checklist.append("Assert formulas do not contain _xlfn, _xludf, IFNA, XLOOKUP, FILTER, UNIQUE, or AGGREGATE unless the public workbook template already uses that function and it recalculates successfully.")
        checklist.append("Assert the generated formulas are ordinary formulas Excel can recalculate after save. Do not write CSE/array formulas as plain strings; compute target values instead when the only reliable public solution requires an array formula cache.")
    if "workbook_lookup" in features:
        checklist.append("Assert lookup conditions, selected header/date/category, fallback text, and payload-vs-source-item choice are all bound before code generation.")
        checklist.append("Assert fallback literal casing matches the public instruction or workbook template exactly.")
    if "workbook_block_sort" in features:
        checklist.append("Assert blank-separated block boundaries, sort key column, descending/ascending flag, and whole-row movement before saving.")
        checklist.append("Assert formula sort keys have numeric evaluated keys before rows are reordered.")
    if "workbook_word_pair" in features:
        checklist.append("Assert the word-pair comparator uses original positional characters and final case-insensitive sorting of the two-column result range.")
        checklist.append("Assert output pair direction follows the public transformation direction, such as S-word first and vowel-replacement word second.")
        checklist.append("Assert the candidate word pool comes only from the public source dictionary/list range and not from target or helper columns.")
    if "workbook_weighted_average" in features:
        checklist.append("Assert each target row/column weighted-average formula or value is derived from the corresponding public sample/template row.")
    if "style" in features:
        checklist.append("Assert style-bearing target cells preserve or copy intended number formats/styles.")
    return checklist


def _spreadsheet_repair_bias(features: set[str]) -> list[str]:
    bias = ["Repair workbook tasks by editing the smallest target range, not regenerating the workbook."]
    if "formula" in features:
        bias.append("If formula/cache evidence is weak, fix formula placement/reference pattern; Excel recalculation is deterministic postprocess.")
    if "range" in features:
        bias.append("If output range is shifted, repair anchor cell and dimensions before changing formulas/values.")
    return bias


def _single_table_lessons(features: set[str]) -> list[str]:
    lessons = [
        "Prefer a compact direct pandas transform with explicit final projection.",
        "Keep temporary helper columns private and remove them before output.",
    ]
    if "sort" in features:
        lessons.append("For top/sort tasks, sort before limiting and preserve stable tie behavior unless public text says otherwise.")
    if "numeric" in features:
        lessons.append("Make rounding and numeric dtype conversion explicit at the final value-production step.")
    return lessons


def _single_table_checklist(features: set[str]) -> list[str]:
    checklist = ["Assert required input columns exist and final output file name is correct."]
    if "sort" in features:
        checklist.append("Assert final output is sorted by all public keys/directions.")
    return checklist


def _profile_summary(data_profiling: dict[str, Any]) -> str:
    if not isinstance(data_profiling, dict) or not data_profiling:
        return ""
    table_count = len(data_profiling)
    column_count = 0
    for profile in data_profiling.values():
        columns = profile.get("columns") if isinstance(profile, dict) else None
        if isinstance(columns, dict):
            column_count += len(columns)
        elif isinstance(columns, list):
            column_count += len(columns)
    if not column_count:
        return ""
    return f"Public profile available for {table_count} inputs and about {column_count} columns; use these names exactly."


def _dedupe(items: list[str]) -> list[str]:
    seen = set()
    result = []
    for item in items:
        if item in seen:
            continue
        seen.add(item)
        result.append(item)
    return result


def _text_char_count(items: list[str]) -> int:
    return sum(len(str(item)) for item in items)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _sha256_payload(payload: Any) -> str:
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()
