from __future__ import annotations

import re
from typing import Any, Iterable

from .evidence_normalization import expand_public_evidence


SELF_ANALYSIS_TEMPLATE: dict[str, Any] = {
    "schema_version": "dataflow.sdk_lesson_self_analysis_template.v1",
    "operation_family": "join | groupby | pivot | sort | numeric | string_formatting | schema_projection | workbook_range | formula | output_path | other",
    "observed_problem": "execution_error | missing_output | schema_order | row_count | wrong_grain | helper_leak | semantic_ambiguity | no_observed_problem",
    "supporting_public_evidence": [
        "task words",
        "input columns/ranges",
        "public profile",
        "code/static signal",
        "execution report",
        "public validator/finalizer report",
    ],
    "candidate_lesson_ids": ["at most 3 lesson ids"],
    "rejected_lesson_ids": ["lesson ids rejected because evidence is missing, denied, family-mismatched, or scope-unsafe"],
    "minimal_applicable_lesson_ids": ["fewest lesson ids needed for the observed problem"],
    "allowed_repair_scope": ["smallest public repair scopes"],
    "protected_invariants": [
        "output artifact exists",
        "schema/order",
        "row grain/cardinality",
        "workbook target range",
    ],
}

_MAX_APPLY_NOW = 2
# Observe-only ids are audit metadata, not prompt prose. Keep the bounded
# candidate pool visible so a relevant lesson is not mistaken for a retrieval
# miss merely because three unrelated lexical hits ranked above it.
_MAX_OBSERVE_ONLY = 12
_MAX_APPLY_PER_FAMILY = 1

_FAMILY_ALIASES: dict[str, set[str]] = {
    "join": {"join", "entity_matching", "schema_linking", "mapping_lifecycle"},
    "groupby": {"aggregation", "groupby", "groupby_pivot_semantics"},
    "pivot": {"pivot", "aggregation", "groupby_pivot_semantics"},
    "sort": {"sort", "topk"},
    "numeric": {"numeric", "numeric_transform", "numeric_formatting", "rounding"},
    "string_formatting": {"string", "string_formatting", "standardization", "mapping", "literal_mapping", "category_mapping"},
    "schema_projection": {"schema_projection", "code_hygiene", "artifact_finalizer", "output_path"},
    "output_path": {"output_path", "code_hygiene", "artifact_finalizer"},
    "rule_table": {"rule_table", "schema_projection", "code_hygiene", "sort", "string_formatting", "join"},
    "date_time": {"date_time", "date", "datetime", "time", "code_hygiene"},
    "workbook_range": {"target_range", "range", "workbook", "workbook_hygiene", "style", "formatting"},
    "formula": {"formula", "recalc"},
    "workbook_word_pair": {"string_pattern", "string_pair_transform", "workbook", "sort", "target_anchor"},
    "null": {"null_semantics", "string_formatting"},
}


def lesson_recall_manifest() -> dict[str, Any]:
    return {
        "schema_version": "dataflow.sdk_lesson_recall_manifest.v1",
        "self_analysis_template": SELF_ANALYSIS_TEMPLATE,
        "max_apply_now": _MAX_APPLY_NOW,
        "max_apply_per_family": _MAX_APPLY_PER_FAMILY,
        "max_observe_only": _MAX_OBSERVE_ONLY,
        "family_aliases": {key: sorted(value) for key, value in sorted(_FAMILY_ALIASES.items())},
        "runtime_policy": [
            "diagnose observed failure before applying sparse lesson text",
            "separate apply_now, observe_only, and blocked lesson candidates",
            "initial generation uses observe-only metadata by default",
            "repair may apply only the minimum evidence-backed lesson set",
        ],
    }


def build_lesson_recall_decision(
    *,
    operation_family: str,
    operation_families: Iterable[str] | None = None,
    observed_problem: str,
    modality: str,
    public_evidence: Iterable[str],
    lesson_items: Iterable[dict[str, Any]],
    allowed_scope: Iterable[str] = (),
    protected_invariants: Iterable[str] = (),
    runtime_phase: str = "initial",
    max_apply_now: int = _MAX_APPLY_NOW,
    max_observe_only: int = _MAX_OBSERVE_ONLY,
) -> dict[str, Any]:
    """Build an evidence-first lesson recall decision.

    This object is intentionally stricter than raw lesson matching. A raw match
    says "this lesson has lexical overlap"; this decision says whether the
    lesson should be applied now, observed as metadata, or blocked.
    """
    primary_family = _canonical_operation_family(operation_family)
    families = _ordered_operation_families([primary_family, *(operation_families or [])])
    phase = str(runtime_phase or "initial").strip().lower()
    evidence = sorted(expand_public_evidence(public_evidence or set()))
    scopes = _dedupe(str(item) for item in allowed_scope)
    invariants = _dedupe(str(item) for item in protected_invariants)
    problem = str(observed_problem or "no_observed_problem").strip() or "no_observed_problem"

    candidates: list[dict[str, Any]] = []
    for raw in lesson_items:
        if not isinstance(raw, dict):
            continue
        candidate = _classify_candidate(
            raw,
            operation_families=families,
            observed_problem=problem,
            public_evidence=evidence,
            allowed_scope=scopes,
            runtime_phase=phase,
        )
        if candidate:
            candidates.append(candidate)

    apply_now = _select_apply_now(candidates, max_apply_now=max_apply_now)
    observe_only = [item for item in candidates if item["decision"] == "observe_only"][:max_observe_only]
    blocked = [item for item in candidates if item["decision"] == "blocked"]
    suppressed = _suppressed_apply_now_candidates(candidates, apply_now)
    selected_ids = [item["lesson_id"] for item in apply_now]

    return {
        "schema_version": "dataflow.sdk_lesson_recall_decision.v1",
        "operation_family": primary_family,
        "operation_families": families,
        "observed_problem": problem,
        "runtime_phase": phase,
        "public_evidence": evidence,
        "lesson_self_analysis_template": SELF_ANALYSIS_TEMPLATE,
        "candidate_count": len(candidates),
        "apply_now": apply_now,
        "observe_only": observe_only,
        "blocked": blocked[: max(3, max_apply_now)],
        "suppressed_by_family_budget": suppressed[: max(3, max_apply_now)],
        "minimal_applicable_lesson_ids": selected_ids[:max_apply_now],
        "apply_now_ids": [item["lesson_id"] for item in apply_now],
        "observe_only_ids": [item["lesson_id"] for item in observe_only],
        "blocked_ids": [item["lesson_id"] for item in blocked],
        "suppressed_by_family_budget_ids": [item["lesson_id"] for item in suppressed],
        "allowed_scope": scopes,
        "protected_invariants": invariants,
        "decision": _overall_decision(phase=phase, problem=problem, apply_now=apply_now, observe_only=observe_only),
        "precision_policy": [
            "a raw lexical lesson match is not enough to apply a lesson",
            "apply_now requires eligibility, family compatibility, no deny evidence, and public scope support",
            "multi-family recall may apply at most one lesson per operation family and at most two lessons total by default",
            "initial generation receives observe-only candidates as metadata by default; lesson prose is for repair or explicit override",
            "when evidence is missing, inspect more or keep the lesson blocked instead of broad repair",
        ],
        "recall_policy": [
            "diagnose the operation family set and observed problem before retrieval",
            "use static code, execution, hygiene, and public report signals to recover non-obvious lessons",
            "keep blocked candidates so false negatives can be audited without injecting unsafe lesson text",
        ],
    }


def selected_lesson_items_for_decision(
    lesson_items: Iterable[dict[str, Any]],
    decision: dict[str, Any],
    *,
    include_observe_only_when_initial: bool = False,
) -> list[dict[str, Any]]:
    ids = set(decision.get("apply_now_ids") or [])
    if include_observe_only_when_initial and str(decision.get("runtime_phase") or "") == "initial":
        ids.update(str(item) for item in decision.get("observe_only_ids") or [])
    selected: list[dict[str, Any]] = []
    for item in lesson_items:
        if not isinstance(item, dict):
            continue
        lesson_id = str(item.get("lesson_id") or "")
        if lesson_id not in ids:
            continue
        selected.append(item)
    return selected


def operation_family_from_failure_families(failure_families: Iterable[str]) -> str:
    families = operation_families_from_failure_families(failure_families)
    return families[0] if families else "other"


def operation_families_from_failure_families(failure_families: Iterable[str]) -> list[str]:
    priority = (
        "workbook_word_pair",
        "join",
        "groupby",
        "pivot",
        "sort",
        "numeric_transform",
        "string_formatting",
        "string",
        "standardization",
        "rule_table",
        "schema_projection",
        "output_path",
        "formula",
        "target_range",
        "workbook_word_pair",
        "null_semantics",
    )
    normalized = {_canonical_operation_family(item) for item in failure_families}
    result: list[str] = []
    for family in priority:
        norm = _canonical_operation_family(family)
        if norm in normalized and norm not in result:
            result.append(norm)
    for family in normalized:
        if family not in result:
            result.append(family)
    if "workbook_word_pair" in result:
        result = [family for family in result if family != "workbook_range"]
    return result or ["other"]


def observed_problem_from_failure_families(failure_families: Iterable[str]) -> str:
    families = {_normalize_family(item) for item in failure_families}
    if families & {"syntax", "import_dependency", "code_writer_output"}:
        return "execution_error"
    if "output_path" in families:
        return "missing_output"
    if families & {"join", "groupby", "pivot"}:
        return "wrong_grain"
    if "schema_projection" in families:
        return "schema_order"
    if "sort" in families:
        return "schema_order"
    if families & {"numeric_transform", "null_semantics", "string_formatting"}:
        return "semantic_ambiguity"
    if families & {"formula", "target_range", "workbook_word_pair"}:
        return "semantic_ambiguity"
    return "no_observed_problem" if not families else "semantic_ambiguity"


def _classify_candidate(
    raw: dict[str, Any],
    *,
    operation_families: list[str],
    observed_problem: str,
    public_evidence: list[str],
    allowed_scope: list[str],
    runtime_phase: str,
) -> dict[str, Any] | None:
    lesson_id = str(raw.get("lesson_id") or "").strip()
    if not lesson_id:
        return None
    missing = _list(raw.get("missing_evidence"))
    denied = _list(raw.get("denied_by_terms"))
    families = _list(raw.get("families"))
    scopes = _list(raw.get("allowed_mutation_scope"))
    matched_family = _matched_operation_family(operation_families, families)
    compatible = bool(matched_family)
    scope_supported = not scopes or not allowed_scope or bool(set(_norm_list(scopes)) & set(_norm_list(allowed_scope)))
    eligible = bool(raw.get("eligible")) and not missing and not denied

    blocked_reasons: list[str] = []
    if not eligible:
        if missing:
            blocked_reasons.append("missing_required_public_evidence")
        if denied:
            blocked_reasons.append("deny_terms_present")
        if not raw.get("eligible") and not missing and not denied:
            blocked_reasons.append("lesson_marked_ineligible")
    if not compatible:
        blocked_reasons.append("operation_family_mismatch")
    if not scope_supported:
        blocked_reasons.append("repair_scope_not_supported")

    if blocked_reasons:
        decision = "blocked"
    elif runtime_phase == "initial" and _initial_apply_now_allowed(raw, observed_problem):
        decision = "apply_now"
    elif runtime_phase == "initial" or observed_problem == "no_observed_problem":
        decision = "observe_only"
    else:
        decision = "apply_now"

    matched_terms = _list(raw.get("matched_terms"))
    public_report_signals = _list(raw.get("public_report_signals"))
    metadata = raw.get("metadata") if isinstance(raw.get("metadata"), dict) else {}
    initial_prompt_priority = str(raw.get("initial_prompt_priority") or metadata.get("initial_prompt_priority") or "").strip().lower()
    supporting = _dedupe([
        *(f"matched_term:{term}" for term in matched_terms),
        *(f"public_evidence:{item}" for item in public_evidence),
        *(f"scope:{scope}" for scope in scopes if not allowed_scope or _normalize(scope) in set(_norm_list(allowed_scope))),
    ])
    return {
        "lesson_id": lesson_id,
        "title": str(raw.get("title") or ""),
        "decision": decision,
        "runtime_phase": runtime_phase,
        "matched_operation_family": matched_family,
        "families": families,
        "score": raw.get("score"),
        "initial_prompt_priority": initial_prompt_priority,
        "initial_prompt_priority_rank": _initial_priority_rank(initial_prompt_priority),
        "matched_terms": matched_terms,
        "supporting_evidence": supporting[:12],
        "missing_evidence": missing,
        "denied_by_terms": denied,
        "blocked_reasons": blocked_reasons,
        "allowed_mutation_scope": scopes,
        "hygiene_rule_codes": _list(raw.get("hygiene_rule_codes")),
        "public_report_signals": public_report_signals,
        "matched_public_report_signals": [
            signal for signal in public_report_signals if _normalize(signal) in set(_norm_list(matched_terms))
        ],
    }


def _initial_apply_now_allowed(raw: dict[str, Any], observed_problem: str) -> bool:
    metadata = raw.get("metadata") if isinstance(raw.get("metadata"), dict) else {}
    priority = str(raw.get("initial_prompt_priority") or metadata.get("initial_prompt_priority") or "").strip().lower()
    if priority not in {"high", "critical", "always"}:
        return False
    matched_terms = set(_norm_list(_list(raw.get("matched_terms"))))
    public_report_signals = set(_norm_list(_list(raw.get("public_report_signals"))))
    has_specific_public_report_hit = bool(public_report_signals & matched_terms)
    if not matched_terms and not has_specific_public_report_hit:
        return False
    required_terms = _list(metadata.get("initial_prompt_required_terms"))
    if required_terms:
        if not has_specific_public_report_hit and not set(_norm_list(required_terms)).issubset(matched_terms):
            return False
    has_prompt = bool(raw.get("prompt_lessons") or raw.get("preflight_checks"))
    return has_prompt


def _overall_decision(*, phase: str, problem: str, apply_now: list[dict[str, Any]], observe_only: list[dict[str, Any]]) -> str:
    if apply_now:
        return "apply_minimal_lessons"
    if phase == "initial" and observe_only:
        return "observe_metadata_only"
    if problem == "no_observed_problem":
        return "no_lesson_application_needed"
    return "inspect_more_or_block_repair"


def _family_compatible(operation_family: str, lesson_families: Iterable[str]) -> bool:
    return bool(_matched_operation_family([operation_family], lesson_families))


def _matched_operation_family(operation_families: Iterable[str], lesson_families: Iterable[str]) -> str:
    families = [_canonical_operation_family(item) for item in operation_families]
    if not families:
        families = ["other"]
    lesson = {_normalize(item) for item in lesson_families}
    for family in families:
        if family in {"other", "semantic_unknown"}:
            return family
        allowed = {_normalize(item) for item in _FAMILY_ALIASES.get(family, {family})}
        if allowed & lesson:
            return family
    return ""


def _select_apply_now(candidates: list[dict[str, Any]], *, max_apply_now: int) -> list[dict[str, Any]]:
    selected: list[dict[str, Any]] = []
    per_family: dict[str, int] = {}
    ranked = sorted(candidates, key=_apply_now_sort_key)
    for item in ranked:
        if item.get("decision") != "apply_now":
            continue
        family = str(item.get("matched_operation_family") or "other")
        if per_family.get(family, 0) >= _MAX_APPLY_PER_FAMILY:
            continue
        selected.append(item)
        per_family[family] = per_family.get(family, 0) + 1
        if len(selected) >= max_apply_now:
            break
    return selected


def _suppressed_apply_now_candidates(
    candidates: list[dict[str, Any]],
    selected: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    selected_ids = {str(item.get("lesson_id") or "") for item in selected}
    return [
        item
        for item in sorted(candidates, key=_apply_now_sort_key)
        if item.get("decision") == "apply_now" and str(item.get("lesson_id") or "") not in selected_ids
    ]


def _apply_now_sort_key(item: dict[str, Any]) -> tuple[Any, ...]:
    public_report_hits = len(item.get("matched_public_report_signals") or [])
    priority = int(item.get("initial_prompt_priority_rank") or 0)
    phase = str(item.get("runtime_phase") or "").strip().lower()
    families = {_normalize_family(value) for value in _list(item.get("families"))}
    acceptance_safety_hits = public_report_hits if "acceptance_safety" in families else 0
    if phase == "initial":
        return (
            -acceptance_safety_hits,
            -public_report_hits,
            -priority,
            -float(item.get("score") or 0.0),
            str(item.get("lesson_id") or ""),
        )
    return (-acceptance_safety_hits, -public_report_hits, -float(item.get("score") or 0.0), -priority, str(item.get("lesson_id") or ""))


def _initial_priority_rank(priority: str) -> int:
    return {
        "critical": 4,
        "always": 4,
        "high": 3,
        "medium": 2,
        "normal": 1,
    }.get(str(priority or "").strip().lower(), 0)


def _ordered_operation_families(values: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for value in values:
        family = _canonical_operation_family(value)
        if not family or family in seen:
            continue
        seen.add(family)
        result.append(family)
    return result or ["other"]


def _family_compatible_legacy(operation_family: str, lesson_families: Iterable[str]) -> bool:
    family = _canonical_operation_family(operation_family)
    if family in {"other", "semantic_unknown"}:
        return True
    allowed = {_normalize(item) for item in _FAMILY_ALIASES.get(family, {family})}
    lesson = {_normalize(item) for item in lesson_families}
    return bool(allowed & lesson)


def _canonical_operation_family(family: str) -> str:
    normalized = _normalize_family(family)
    aliases = {
        "numeric_transform": "numeric",
        "rounding": "numeric",
        "string": "string_formatting",
        "standardization": "string_formatting",
        "mapping": "string_formatting",
        "literal_mapping": "string_formatting",
        "category_mapping": "string_formatting",
        "target_range": "workbook_range",
        "range": "workbook_range",
        "workbook_hygiene": "workbook_range",
        "aggregation": "groupby",
        "topk": "sort",
        "null_semantics": "null",
        "date": "date_time",
        "datetime": "date_time",
        "time": "date_time",
    }
    return aliases.get(normalized, normalized or "other")


def _normalize_family(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(value).lower()).strip("_")


def _normalize(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(value).lower()).strip()


def _norm_list(values: Iterable[str]) -> list[str]:
    return [_normalize(value) for value in values]


def _list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value] if value.strip() else []
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    if isinstance(value, tuple):
        return [str(item).strip() for item in value if str(item).strip()]
    return [str(value).strip()] if str(value).strip() else []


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
