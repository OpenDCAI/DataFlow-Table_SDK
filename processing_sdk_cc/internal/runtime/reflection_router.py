from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable

from .lesson_bank import match_bank_lessons
from .lesson_recall import (
    build_lesson_recall_decision,
    observed_problem_from_failure_families,
    operation_families_from_failure_families,
    operation_family_from_failure_families,
    selected_lesson_items_for_decision,
)
from .skill_registry import build_skill_context


@dataclass(frozen=True)
class ReflectionEvidence:
    task_objective: str
    modality: str
    generated_code: str = ""
    execution_error: str = ""
    execution_returncode: int | None = None
    hygiene_report: dict[str, Any] = field(default_factory=dict)
    finalizer_reports: list[dict[str, Any]] = field(default_factory=list)
    public_validation_report: dict[str, Any] = field(default_factory=dict)
    public_evidence: set[str] = field(default_factory=set)


@dataclass(frozen=True)
class ReflectionDecision:
    schema_version: str
    failure_families: tuple[str, ...]
    selected_skills: dict[str, Any]
    selected_lessons: list[dict[str, Any]]
    lesson_recall_decision: dict[str, Any]
    bounded_repair_plan: dict[str, Any]
    stop_reasons: tuple[str, ...]
    runtime_policy: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


_FAMILY_PATTERNS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "provider_error",
        (
            "provider/runtime error",
            "provider query timed out",
            "transient provider",
            "no available accounts",
            "api error",
            "failed to authenticate",
            "token quota",
            "quota is not enough",
            "insufficient quota",
        ),
    ),
    ("syntax", ("syntaxerror", "indentationerror", "eof while scanning", "unterminated string")),
    ("import_dependency", ("modulenotfounderror", "importerror", "no module named")),
    (
        "code_writer_output",
        (
            "empty_solution_script",
            "missing_solution_script",
            "future_intent_solution_script",
            "pre_execution_script_guard",
            "final_script is missing",
            "complete argparse cli processing script",
            "blank solution script",
            "plan-only solution script",
            "future-intent prose",
        ),
    ),
    ("output_path", ("no_output", "missing_output", "gt.csv", "output.xlsx", "output file", "file not found", "no such file")),
    ("schema_projection", ("schema", "column order", "helper", "unnamed:", "duplicate column", "missing column", "extra column")),
    ("join", ("mergeerror", "merge", "join", "keyerror", "left_on", "right_on", "candidate join keys")),
    ("groupby", ("groupby", "aggregate", "aggregation", "named aggregation", "pivot_table")),
    ("pivot", ("pivot", "unstack", "wide", "dynamic columns")),
    ("sort", ("sort", "top_k", "top-k", "ascending", "descending", "rank")),
    (
        "workbook_word_pair",
        (
            "word_pair_public_candidate_set_mismatch",
            "word_pair_sort_order_mismatch",
            "word_pair_invalid_pair_definition",
            "word_pair_header_leak",
            "same-vowel",
            "same vowel",
            "s-to-vowel",
        ),
    ),
    ("numeric_transform", ("round", "decimal", "z-score", "z score", "ddof", "numeric", "percentage")),
    ("null_semantics", ("null", "nan", "none", "fillna", "missing", "fallback")),
    ("formula", ("formula", "_xlfn", "_xludf", "xlookup", "ifna", "filter(", "unique(")),
    ("target_range", ("target range", "sheet", "worksheet", "cell", "range", "anchor")),
    ("style", ("style", "format", "number_format", "font", "fill", "border")),
)

_SCOPE_BY_FAMILY: dict[str, tuple[str, ...]] = {
    "syntax": ("generated_code",),
    "import_dependency": ("imports", "generated_code"),
    "code_writer_output": ("code_writer_regenerate_script", "generated_code", "output_path"),
    "output_path": ("output_path",),
    "schema_projection": ("final_projection", "helper_column_removal", "column_order"),
    "join": ("join_key_binding", "join_cardinality", "schema_alignment"),
    "groupby": ("aggregation_block", "final_projection"),
    "pivot": ("pivot_block", "final_projection"),
    "sort": ("sort_key_binding", "sort_direction", "limit_timing"),
    "workbook_word_pair": ("string_match_logic", "target_range", "sort_key_binding", "sort_direction"),
    "numeric_transform": ("numeric_formula_block", "rounding"),
    "string_formatting": ("literal_mapping_condition", "string_format_block", "final_projection"),
    "null_semantics": ("null_handling", "fallback_semantics"),
    "formula": ("formula_cells", "target_range"),
    "target_range": ("target_range",),
    "style": ("styles", "target_range"),
}

_MAX_FAILURE_FAMILIES = 4
_MAX_REPAIR_SCOPES = 6
_CSV_EXCLUDED_FAILURE_FAMILIES = {"formula", "target_range", "style"}


def build_reflection_context(
    *,
    task_objective: str,
    modality: str | None,
    generated_code: str = "",
    execution_result: dict[str, Any] | None = None,
    hygiene_report: dict[str, Any] | None = None,
    finalizer_reports: list[dict[str, Any]] | None = None,
    public_validation_report: dict[str, Any] | None = None,
    public_evidence: set[str] | None = None,
) -> dict[str, Any]:
    evidence = ReflectionEvidence(
        task_objective=task_objective or "",
        modality=modality or _infer_modality(task_objective, generated_code, finalizer_reports or []),
        generated_code=generated_code or "",
        execution_error=_execution_error_text(execution_result or {}),
        execution_returncode=_execution_returncode(execution_result or {}),
        hygiene_report=hygiene_report or {},
        finalizer_reports=finalizer_reports or [],
        public_validation_report=public_validation_report or {},
        public_evidence=set(public_evidence or set()),
    )
    decision = route_reflection(evidence)
    return decision.to_dict()


def route_reflection(evidence: ReflectionEvidence) -> ReflectionDecision:
    failure_families = classify_failure_families(evidence)
    if not failure_families or "provider_error" in failure_families:
        skill_context = _empty_skill_context(evidence.modality)
        lesson_matches = []
    else:
        skill_context = build_skill_context(
            task_objective=evidence.task_objective,
            modality=evidence.modality,
            public_evidence=evidence.public_evidence,
            failure_families=failure_families,
        )
        lesson_matches = match_bank_lessons(
            task_objective=_reflection_search_text(evidence, failure_families),
            modality=evidence.modality,
            public_evidence=evidence.public_evidence,
            generated_code=evidence.generated_code,
            execution_error=evidence.execution_error,
            public_report=json.dumps(
                {
                    "hygiene_report": evidence.hygiene_report,
                    "finalizer_reports": evidence.finalizer_reports,
                    "public_validation_report": evidence.public_validation_report,
                },
                ensure_ascii=False,
                default=str,
            ),
            min_score=0.04,
            max_matches=8,
        )
        lesson_matches = _filter_lessons_by_failure_family(lesson_matches, failure_families)
    raw_selected_lessons = [match.to_prompt_item() for match in lesson_matches]
    lesson_recall_decision = build_lesson_recall_decision(
        operation_family=operation_family_from_failure_families(failure_families),
        operation_families=operation_families_from_failure_families(failure_families),
        observed_problem=_observed_problem_for_reflection(evidence, failure_families),
        modality=evidence.modality,
        public_evidence=evidence.public_evidence,
        lesson_items=raw_selected_lessons,
        allowed_scope=_repair_scopes(
            failure_families=failure_families,
            skill_context=skill_context,
            eligible_lessons=[match for match in lesson_matches if match.eligible],
        ),
        protected_invariants=_protected_invariants_for_reflection(evidence.modality, failure_families),
        runtime_phase="repair" if failure_families else "initial",
    )
    selected_lessons = selected_lesson_items_for_decision(raw_selected_lessons, lesson_recall_decision)
    eligible_lessons = [match for match in lesson_matches if match.eligible]
    raw_repair_scopes = _repair_scopes(
        failure_families=failure_families,
        skill_context=skill_context,
        eligible_lessons=eligible_lessons,
    )
    repair_scopes, scope_narrowing = _narrow_repair_scopes(
        failure_families=failure_families,
        raw_scopes=raw_repair_scopes,
        max_scopes=_MAX_REPAIR_SCOPES,
    )
    stop_reasons = _stop_reasons(evidence, failure_families, repair_scopes)
    plan = {
        "repair_allowed": bool(repair_scopes) and not stop_reasons,
        "repair_scopes": repair_scopes,
        "raw_repair_scope_count": len(raw_repair_scopes),
        "scope_narrowing": scope_narrowing,
        "strategy": _repair_strategy(failure_families, repair_scopes),
        "preserve_passing_checks": True,
        "max_runtime_repair_rounds": 2,
        "model_repair_instruction": (
            "Repair only within listed scopes. If the failing family is semantic and no eligible lesson or public evidence "
            "supports it, stop and request more inspection rather than broad rewrite."
        ),
    }
    return ReflectionDecision(
        schema_version="dataflow.sdk_reflection_router.v1",
        failure_families=tuple(failure_families),
        selected_skills=skill_context,
        selected_lessons=selected_lessons,
        lesson_recall_decision=lesson_recall_decision,
        bounded_repair_plan=plan,
        stop_reasons=tuple(stop_reasons),
        runtime_policy=(
            "reflection uses public task/profile/code/execution/finalizer evidence only",
            "lesson matches are suggestions until required evidence and deny gates pass",
            "gold answers, expected values, evaluator diffs, and task ids are forbidden runtime inputs",
            "two failed bounded repairs with the same blocker should stop rather than keep spending tokens",
        ),
    )


def classify_failure_families(evidence: ReflectionEvidence) -> list[str]:
    if _runtime_accepted(evidence) and not _execution_failed(evidence):
        return []
    families = _filter_families_by_modality(evidence.modality, _ranked_failure_families(evidence))
    families = _promote_high_confidence_family_overrides(evidence, families)
    if "provider_error" in families:
        return ["provider_error"]
    if "code_writer_output" in families and _pre_execution_code_writer_block(evidence):
        return ["code_writer_output"]
    if _pivot_shape_mismatch(evidence) and "pivot" not in families:
        families = ["pivot", *families]
    if not families and _execution_failed(evidence):
        families.append("execution")
    if not families and evidence.generated_code:
        families.append("semantic_unknown")
    return _dedupe(families)[:_MAX_FAILURE_FAMILIES]


def _promote_high_confidence_family_overrides(evidence: ReflectionEvidence, families: list[str]) -> list[str]:
    text = "\n".join(
        [
            evidence.execution_error,
            json.dumps(evidence.public_validation_report, ensure_ascii=False, default=str),
            json.dumps(evidence.hygiene_report, ensure_ascii=False, default=str),
            json.dumps(evidence.finalizer_reports, ensure_ascii=False, default=str),
        ]
    ).lower()
    promoted: list[str] = []
    if (
        "multi_metric_groupby_pivot_drops_non_pivot_metrics" in text
        or "pivot_drops_named_aggregate_metrics" in text
    ):
        promoted.append("pivot")
    if "public_single_key_merge_uses_extra_keys" in text or "public_single_key_merge_reintroduced_extra_key_filter" in text:
        promoted.append("join")
    return _dedupe([*promoted, *families])


def reflection_manifest() -> dict[str, Any]:
    return {
        "schema_version": "dataflow.sdk_reflection_router_manifest.v1",
        "known_failure_families": [family for family, _ in _FAMILY_PATTERNS],
        "max_failure_families": _MAX_FAILURE_FAMILIES,
        "max_repair_scopes": _MAX_REPAIR_SCOPES,
        "family_ranking_policy": {
            "execution_error_weight": 4.0,
            "public_validation_report_weight": 3.0,
            "hygiene_report_weight": 2.5,
            "finalizer_report_weight": 1.0,
            "purpose": "prefer direct failure evidence and cap broad report text to avoid prompt-diluting lesson replay",
        },
        "scope_by_family": {key: list(value) for key, value in sorted(_SCOPE_BY_FAMILY.items())},
        "runtime_policy": [
            "public evidence only",
            "lesson applicability gates before repair",
            "lesson recall uses explicit self-analysis and apply/observe/block decisions",
            "bounded repair scopes",
            "preservation gate before batch promotion",
        ],
    }


def write_reflection_manifest(path: str | Path) -> None:
    Path(path).write_text(
        json.dumps(reflection_manifest(), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def _repair_scopes(
    *,
    failure_families: list[str],
    skill_context: dict[str, Any],
    eligible_lessons: Iterable[Any],
) -> list[str]:
    scopes: list[str] = []
    for family in failure_families:
        scopes.extend(_SCOPE_BY_FAMILY.get(family, ()))
    scopes.extend(str(item) for item in skill_context.get("allowed_repair_scopes", []))
    for match in eligible_lessons:
        scopes.extend(str(item) for item in match.lesson.allowed_mutation_scope)
    return _dedupe(scopes)


def _narrow_repair_scopes(
    *,
    failure_families: list[str],
    raw_scopes: list[str],
    max_scopes: int,
) -> tuple[list[str], dict[str, Any]]:
    raw = _dedupe(raw_scopes)
    if len(raw) <= max_scopes:
        return raw, {
            "applied": False,
            "reason": "within_budget",
            "max_repair_scopes": max_scopes,
            "raw_scope_count": len(raw),
            "dropped_scopes": [],
        }

    prioritized: list[str] = []
    active_families: list[str] = []
    for family in failure_families:
        family_scopes = [scope for scope in _SCOPE_BY_FAMILY.get(family, ()) if scope in raw]
        if not family_scopes:
            continue
        before = len(prioritized)
        for scope in family_scopes:
            if len(prioritized) >= max_scopes:
                break
            prioritized.append(scope)
        if len(prioritized) > before:
            active_families.append(family)
        if len(prioritized) >= max_scopes:
            break

    if len(prioritized) < max_scopes:
        for scope in raw:
            if scope in prioritized:
                continue
            prioritized.append(scope)
            if len(prioritized) >= max_scopes:
                break

    narrowed = _dedupe(prioritized)[:max_scopes]
    dropped = [scope for scope in raw if scope not in narrowed]
    return narrowed, {
        "applied": True,
        "reason": "raw_repair_scopes_exceeded_budget",
        "max_repair_scopes": max_scopes,
        "raw_scope_count": len(raw),
        "narrowed_scope_count": len(narrowed),
        "primary_failure_family": failure_families[0] if failure_families else "",
        "active_failure_families": active_families,
        "dropped_scopes": dropped,
        "policy": "prefer scopes belonging to the highest-ranked public failure families before model repair",
    }


def _repair_strategy(failure_families: list[str], repair_scopes: list[str]) -> str:
    if not repair_scopes:
        return "blocked_pending_public_evidence"
    if any(family in failure_families for family in ("syntax", "import_dependency", "code_writer_output", "output_path")):
        return "deterministic_or_small_code_hygiene_repair"
    if any(
        family in failure_families
        for family in ("schema_projection", "sort", "workbook_word_pair", "numeric_transform", "null_semantics")
    ):
        return "localized_semantic_repair"
    if any(family in failure_families for family in ("join", "groupby", "pivot", "formula", "target_range")):
        return "bounded_plan_repair_after_evidence_check"
    return "inspect_more_or_stop"


def _protected_invariants_for_reflection(modality: str, failure_families: list[str]) -> list[str]:
    invariants = [
        "output artifact existence must not regress",
        "final schema/order must not regress",
    ]
    families = set(failure_families)
    if families & {"join", "groupby", "pivot"}:
        invariants.append("row grain/cardinality must stay public-evidence-bound")
    if "sort" in families:
        invariants.append("sort key/direction and top-k timing must stay public-evidence-bound")
    if families & {"numeric_transform", "null_semantics"}:
        invariants.append("numeric/null conventions must be derived from public wording")
    if (modality or "").lower() == "xlsx" or families & {"target_range", "formula", "style", "workbook_word_pair"}:
        invariants.append("workbook target sheet/range must not drift")
    return invariants


def _observed_problem_for_reflection(evidence: ReflectionEvidence, failure_families: list[str]) -> str:
    if _execution_failed(evidence):
        return "execution_error"
    return observed_problem_from_failure_families(failure_families)


def _filter_lessons_by_failure_family(lesson_matches: list[Any], failure_families: list[str]) -> list[Any]:
    if not failure_families:
        return lesson_matches
    allowed = _allowed_lesson_families(failure_families)
    filtered = [
        match
        for match in lesson_matches
        if set(_normalize(family) for family in match.lesson.families) & allowed
    ]
    return filtered or lesson_matches[:2]


def _ranked_failure_families(evidence: ReflectionEvidence) -> list[str]:
    source_texts = [
        (evidence.execution_error.lower(), 4.0),
        (json.dumps(evidence.public_validation_report, ensure_ascii=False, default=str).lower(), 3.0),
        (json.dumps(evidence.hygiene_report, ensure_ascii=False, default=str).lower(), 2.5),
        (json.dumps(evidence.finalizer_reports, ensure_ascii=False, default=str).lower(), 1.0),
    ]
    scored: list[tuple[float, int, str]] = []
    for priority, (family, patterns) in enumerate(_FAMILY_PATTERNS):
        score = 0.0
        for text, weight in source_texts:
            if not text:
                continue
            matched_count = sum(1 for pattern in patterns if pattern in text)
            if matched_count:
                score += weight * matched_count
        if score > 0:
            scored.append((score, priority, family))
    scored.sort(key=lambda item: (-item[0], item[1], item[2]))
    return [family for _, _, family in scored]


def _filter_families_by_modality(modality: str, families: list[str]) -> list[str]:
    if (modality or "").lower() != "csv":
        return families
    return [family for family in families if family not in _CSV_EXCLUDED_FAILURE_FAMILIES]


def _allowed_lesson_families(failure_families: list[str]) -> set[str]:
    aliases: dict[str, tuple[str, ...]] = {
        "syntax": ("code_hygiene",),
        "import_dependency": ("code_hygiene",),
        "code_writer_output": ("code_hygiene", "artifact_finalizer", "output_path"),
        "output_path": ("code_hygiene", "schema_projection"),
        "schema_projection": ("schema_projection", "code_hygiene"),
        "join": ("join", "entity_matching", "schema_linking", "mapping_lifecycle"),
        "groupby": ("aggregation", "groupby", "groupby_pivot_semantics"),
        "pivot": ("pivot", "aggregation", "groupby_pivot_semantics"),
        "sort": ("sort", "topk"),
        "workbook_word_pair": ("string_pattern", "string_pair_transform", "workbook", "sort", "target_anchor"),
        "numeric_transform": ("numeric_transform", "numeric_formatting", "rounding"),
        "null_semantics": ("null_semantics", "string_formatting"),
        "formula": ("formula", "recalc"),
        "target_range": ("target_range", "range"),
        "style": ("style", "formatting"),
    }
    allowed: set[str] = set()
    for family in failure_families:
        allowed.add(_normalize(family))
        allowed.update(_normalize(item) for item in aliases.get(family, ()))
    return allowed


def _stop_reasons(evidence: ReflectionEvidence, failure_families: list[str], repair_scopes: list[str]) -> list[str]:
    reasons: list[str] = []
    if "provider_error" in failure_families:
        reasons.append("provider_runtime_error_retry_later")
        if _is_provider_timeout(evidence):
            reasons.append("provider_timeout")
    if _contains_forbidden_oracle_text(evidence):
        reasons.append("forbidden_oracle_signal_detected")
    semantic_families = {"join", "groupby", "pivot", "formula", "target_range", "workbook_word_pair"}
    if set(failure_families) & semantic_families and not repair_scopes:
        reasons.append("semantic_failure_without_eligible_public_repair_scope")
    if "semantic_unknown" in failure_families and not evidence.public_evidence:
        reasons.append("semantic_unknown_requires_more_public_inspection")
    return reasons


def _is_provider_timeout(evidence: ReflectionEvidence) -> bool:
    text = _failure_evidence_text(evidence)
    return "provider query timed out" in text or "timed out after" in text or "timeout" in text


def _all_public_failure_text(evidence: ReflectionEvidence) -> str:
    chunks = [
        evidence.task_objective,
        evidence.generated_code,
        evidence.execution_error,
        json.dumps(evidence.hygiene_report, ensure_ascii=False, default=str),
        json.dumps(evidence.finalizer_reports, ensure_ascii=False, default=str),
        json.dumps(evidence.public_validation_report, ensure_ascii=False, default=str),
    ]
    return "\n".join(chunks).lower()


def _failure_evidence_text(evidence: ReflectionEvidence) -> str:
    chunks = [
        evidence.execution_error,
        json.dumps(evidence.hygiene_report, ensure_ascii=False, default=str),
        json.dumps(evidence.finalizer_reports, ensure_ascii=False, default=str),
        json.dumps(evidence.public_validation_report, ensure_ascii=False, default=str),
    ]
    return "\n".join(chunks).lower()


def _reflection_search_text(evidence: ReflectionEvidence, families: list[str]) -> str:
    return "\n".join(
        [
            evidence.task_objective,
            " ".join(families),
            evidence.execution_error,
            json.dumps(evidence.hygiene_report, ensure_ascii=False, default=str),
            json.dumps(evidence.finalizer_reports, ensure_ascii=False, default=str),
            json.dumps(evidence.public_validation_report, ensure_ascii=False, default=str),
        ]
    )


def _execution_error_text(execution_result: dict[str, Any]) -> str:
    chunks = []
    for key in ("stderr", "stdout", "error", "message"):
        value = execution_result.get(key)
        if value:
            chunks.append(str(value))
    return "\n".join(chunks)


def _execution_returncode(execution_result: dict[str, Any]) -> int | None:
    if "returncode" not in execution_result:
        return None
    try:
        return int(execution_result.get("returncode") or 0)
    except (TypeError, ValueError):
        return None


def _execution_failed(evidence: ReflectionEvidence) -> bool:
    if evidence.execution_returncode is not None:
        return evidence.execution_returncode != 0
    execution_payload = evidence.public_validation_report.get("execution_result")
    if isinstance(execution_payload, dict) and "returncode" in execution_payload:
        try:
            return int(execution_payload.get("returncode") or 0) != 0
        except (TypeError, ValueError):
            pass
    text = evidence.execution_error.lower()
    if "returncode" in evidence.public_validation_report:
        try:
            return int(evidence.public_validation_report.get("returncode") or 0) != 0
        except (TypeError, ValueError):
            pass
    if re.search(r"\b(error|exception|traceback|keyerror|valueerror|modulenotfounderror|importerror|syntaxerror)\b", text):
        return True
    if re.search(r"\bwarning\b", text) and not re.search(r"\berror\b|\bexception\b|\btraceback\b", text):
        return False
    if text:
        return True
    report_text = json.dumps(evidence.public_validation_report, default=str).lower()
    return "ok': false" in report_text or '"ok": false' in report_text


def _pre_execution_code_writer_block(evidence: ReflectionEvidence) -> bool:
    guard = evidence.hygiene_report.get("pre_execution_script_guard")
    if not isinstance(guard, dict) or guard.get("valid") is True:
        return False
    codes = {
        str(issue.get("code") or "")
        for issue in guard.get("issues") or []
        if isinstance(issue, dict)
    }
    return bool(codes & {"empty_solution_script", "missing_solution_script", "future_intent_solution_script"})


def _pivot_shape_mismatch(evidence: ReflectionEvidence) -> bool:
    failure_text = _failure_evidence_text(evidence)
    if "length mismatch" not in failure_text:
        return False
    code_text = str(evidence.generated_code or "").lower()
    task_text = str(evidence.task_objective or "").lower()
    return (
        "pivot" in code_text
        or "pivot_table" in code_text
        or ".unstack(" in code_text
        or ".index=[0]" in code_text.replace(" ", "")
        or "pivot" in task_text
        or "into columns" in task_text
    )


def _runtime_accepted(evidence: ReflectionEvidence) -> bool:
    return bool(evidence.public_validation_report.get("runtime_accepted"))


def _infer_modality(task_objective: str, generated_code: str, finalizer_reports: list[dict[str, Any]]) -> str:
    text = "\n".join(
        [
            task_objective,
            generated_code,
            json.dumps(finalizer_reports, ensure_ascii=False, default=str),
        ]
    ).lower()
    if any(token in text for token in ("xlsx", "workbook", "worksheet", "openpyxl", "output.xlsx")):
        return "xlsx"
    return "csv"


def _contains_forbidden_oracle_text(evidence: ReflectionEvidence) -> bool:
    text = _failure_evidence_text(evidence)
    forbidden = (
        "ground truth",
        "expected answer",
        "expected output",
        "evaluator diff",
        "oracle feedback",
        "oracle signal",
        "oracle score",
        "oracle diff",
        "gold answer",
        "gold output",
        "gold label",
        "gold file",
        "gold score",
    )
    return any(token in text for token in forbidden)


def _empty_skill_context(modality: str) -> dict[str, Any]:
    return {
        "schema_version": "dataflow.sdk_skill_context.v1",
        "modality": modality or "",
        "selected_skills": [],
        "workflow_hooks": [],
        "allowed_repair_scopes": [],
        "runtime_policy": [
            "provider/runtime failures are infrastructure blockers; do not apply semantic skills or lessons",
        ],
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


def _normalize(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(text).lower()).strip()
