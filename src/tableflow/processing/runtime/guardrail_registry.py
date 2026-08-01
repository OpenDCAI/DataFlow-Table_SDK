from __future__ import annotations

import inspect
import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .hygiene_memory import HYGIENE_MEMORY_RULES
from ..memory.lesson_registry import LessonMatch, lesson_registry_manifest, match_lessons
from .lesson_bank import lesson_bank_manifest, match_bank_lessons


@dataclass(frozen=True)
class GuardrailSpec:
    id: str
    stage: str
    modality: str
    family: str
    source: str
    description: str
    mutation_scope: tuple[str, ...] = ()
    enabled_by_default: bool = True
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


_FAMILY_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("lookup", ("lookup", "match", "matrix", "vlookup", "index")),
    ("aggregation", ("sum", "count", "average", "median", "percentile", "group", "aggregate", "rank")),
    ("join_or_mapping", ("join", "merge", "map", "mapping", "state", "year")),
    ("formatting", ("format", "percentage", "weekday", "date", "time", "text", "hashtag", "initial")),
    ("schema_projection", ("delete", "move", "split", "transpose", "unpivot", "filter", "unique", "columns")),
    ("formula_cache", ("formula", "recalc", "cumulative", "drag")),
    ("style_or_range", ("range", "row", "cell", "sheet", "header", "block")),
    ("numeric_hygiene", ("round", "zero", "positive", "negative", "threshold", "weight")),
)


def build_guardrail_catalog() -> dict[str, Any]:
    specs = [
        *workbook_finalizer_guardrail_specs(),
        *hygiene_memory_guardrail_specs(),
        *lesson_guardrail_specs(),
        *lesson_bank_guardrail_specs(),
    ]
    return {
        "schema_version": "tableflow.sdk_guardrail_catalog.v1",
        "guardrail_count": len(specs),
        "by_stage": _count_by(specs, "stage"),
        "by_modality": _count_by(specs, "modality"),
        "by_family": _count_by(specs, "family"),
        "guardrails": [spec.to_dict() for spec in specs],
    }


def workbook_finalizer_guardrail_specs() -> list[GuardrailSpec]:
    from ..finalizers.workbook import api as workbook_public_finalizer

    specs: list[GuardrailSpec] = []
    for name, value in inspect.getmembers(workbook_public_finalizer, inspect.isfunction):
        if not name.startswith("_apply_"):
            continue
        public_name = name.removeprefix("_apply_")
        specs.append(
            GuardrailSpec(
                id=f"workbook_finalizer.{public_name}",
                stage="deterministic_finalizer",
                modality="xlsx",
                family=_family_from_name(public_name),
                source="workbook_public_finalizer",
                description=_humanize_name(public_name),
                mutation_scope=("workbook_output",),
                metadata={
                    "callable": name,
                    "signature": str(inspect.signature(value)),
                },
            )
        )
    return sorted(specs, key=lambda item: item.id)


def hygiene_memory_guardrail_specs() -> list[GuardrailSpec]:
    specs: list[GuardrailSpec] = []
    for code, rule in sorted(HYGIENE_MEMORY_RULES.items()):
        specs.append(
            GuardrailSpec(
                id=f"hygiene_memory.{code}",
                stage="code_hygiene",
                modality="csv",
                family=rule.family,
                source="hygiene_memory",
                description=rule.description,
                mutation_scope=("generated_code", "output_csv"),
                metadata={
                    "risk_level": rule.risk_level,
                    "enabled_profiles": list(rule.enabled_profiles),
                },
            )
        )
    return specs


def lesson_guardrail_specs() -> list[GuardrailSpec]:
    manifest = lesson_registry_manifest()
    specs: list[GuardrailSpec] = []
    for lesson in manifest.get("lessons", []):
        if not isinstance(lesson, dict):
            continue
        specs.append(
            GuardrailSpec(
                id=f"lesson.{lesson.get('id')}",
                stage="lesson_replay",
                modality=str(lesson.get("modality") or ""),
                family=str(lesson.get("family") or ""),
                source="lesson_registry",
                description=str(lesson.get("name") or lesson.get("id") or ""),
                mutation_scope=tuple(str(item) for item in lesson.get("allowed_mutation_scope", [])),
                enabled_by_default=bool(lesson.get("enabled", True)),
                metadata={
                    "trigger_terms": lesson.get("trigger_terms", []),
                    "required_public_evidence": lesson.get("required_public_evidence", []),
                    "known_false_positive_risks": lesson.get("known_false_positive_risks", []),
                },
            )
        )
    return specs


def lesson_bank_guardrail_specs() -> list[GuardrailSpec]:
    manifest = lesson_bank_manifest()
    specs: list[GuardrailSpec] = []
    for lesson in manifest.get("lessons", []):
        if not isinstance(lesson, dict):
            continue
        specs.append(
            GuardrailSpec(
                id=f"lesson_bank.{lesson.get('id')}",
                stage="data_driven_lesson_replay",
                modality=str(lesson.get("modality") or ""),
                family=",".join(str(item) for item in lesson.get("families", [])),
                source=str(lesson.get("source") or "lesson_bank"),
                description=str(lesson.get("title") or lesson.get("id") or ""),
                mutation_scope=tuple(str(item) for item in lesson.get("allowed_mutation_scope", [])),
                enabled_by_default=bool(lesson.get("enabled", True)),
                metadata={
                    "trigger_terms": lesson.get("trigger_terms", []),
                    "static_code_signals": lesson.get("static_code_signals", []),
                    "execution_error_signals": lesson.get("execution_error_signals", []),
                    "public_report_signals": lesson.get("public_report_signals", []),
                    "required_public_evidence": lesson.get("required_public_evidence", []),
                    "deny_terms": lesson.get("deny_terms", []),
                    "hygiene_rule_codes": lesson.get("hygiene_rule_codes", []),
                    "required_subagents": lesson.get("required_subagents", []),
                },
            )
        )
    return specs


def build_compact_guardrail_context(
    *,
    task_objective: str,
    modality: str | None,
    public_evidence: set[str] | None = None,
    max_lessons: int = 5,
) -> dict[str, Any]:
    matches = match_lessons(
        task_objective=task_objective,
        modality=modality,
        public_evidence=public_evidence or set(),
    )
    selected = matches[:max_lessons]
    bank_matches = match_bank_lessons(
        task_objective=task_objective,
        modality=modality,
        public_evidence=public_evidence or set(),
        max_matches=max_lessons,
    )
    return {
        "schema_version": "tableflow.sdk_guardrail_context.v1",
        "modality": modality or "",
        "selected_lessons": [_lesson_match_to_prompt_item(match) for match in selected],
        "selected_lesson_bank_items": [match.to_prompt_item() for match in bank_matches],
        "prompt_hooks": _prompt_hooks_for_matches(selected),
        "lesson_bank_prompt_hooks": _prompt_hooks_for_bank_matches(bank_matches),
        "runtime_policy": [
            "use selected lessons only when all public evidence requirements are satisfied",
            "skip a lesson when required evidence is missing",
            "do not use task ids, gold answers, expected values, or benchmark evaluator feedback",
            "prefer deterministic sanitizer checks before model repair",
            "preserve already-correct artifacts unless a localized public failure is explicit",
        ],
    }


def write_guardrail_catalog(path: str | Path) -> None:
    Path(path).write_text(
        json.dumps(build_guardrail_catalog(), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def _lesson_match_to_prompt_item(match: LessonMatch) -> dict[str, Any]:
    return {
        "lesson_id": match.lesson_id,
        "eligible": match.eligible,
        "score": round(float(match.score), 4),
        "matched_terms": list(match.matched_terms),
        "missing_evidence": list(match.missing_evidence),
    }


def _prompt_hooks_for_matches(matches: list[LessonMatch]) -> list[str]:
    hooks: list[str] = []
    for match in matches:
        if match.eligible:
            hooks.append(f"Apply lesson `{match.lesson_id}` only within its allowed mutation scope.")
        else:
            hooks.append(
                f"Do not apply lesson `{match.lesson_id}` until public evidence is collected: "
                + ", ".join(match.missing_evidence)
            )
    return hooks


def _prompt_hooks_for_bank_matches(matches: list[Any]) -> list[str]:
    hooks: list[str] = []
    for match in matches:
        lesson_id = match.lesson.id
        if match.eligible:
            scopes = ", ".join(match.lesson.allowed_mutation_scope) or "declared scope"
            hooks.append(f"Apply data-driven lesson `{lesson_id}` only within: {scopes}.")
        else:
            blockers = list(match.missing_evidence) + list(match.denied_by_terms)
            hooks.append(
                f"Do not apply data-driven lesson `{lesson_id}` until blockers are resolved: "
                + ", ".join(blockers)
            )
    return hooks


def _family_from_name(name: str) -> str:
    lowered = name.lower()
    for family, keywords in _FAMILY_KEYWORDS:
        if any(keyword in lowered for keyword in keywords):
            return family
    return "general_workbook_hygiene"


def _humanize_name(name: str) -> str:
    return re.sub(r"\s+", " ", name.replace("_", " ")).strip()


def _count_by(specs: list[GuardrailSpec], field_name: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    for spec in specs:
        value = str(getattr(spec, field_name))
        counts[value] = counts.get(value, 0) + 1
    return dict(sorted(counts.items()))
