from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class LessonSpec:
    id: str
    name: str
    family: str
    modality: str
    trigger_terms: tuple[str, ...]
    required_public_evidence: tuple[str, ...]
    preconditions: tuple[str, ...]
    postconditions: tuple[str, ...]
    allowed_mutation_scope: tuple[str, ...]
    known_false_positive_risks: tuple[str, ...] = ()
    enabled: bool = True
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class LessonMatch:
    lesson_id: str
    score: float
    matched_terms: tuple[str, ...]
    missing_evidence: tuple[str, ...]

    @property
    def eligible(self) -> bool:
        return not self.missing_evidence

    def to_dict(self) -> dict[str, Any]:
        return asdict(self) | {"eligible": self.eligible}


BUILTIN_LESSONS: tuple[LessonSpec, ...] = (
    LessonSpec(
        id="workbook_text_marker_extraction",
        name="Workbook text marker extraction",
        family="string_extraction",
        modality="xlsx",
        trigger_terms=("before", "after", "marker", "text", "remove", "strip", "extract"),
        required_public_evidence=("source text cells", "marker string", "target range"),
        preconditions=("marker is present in source cells", "task states which side of marker to keep"),
        postconditions=("target cells preserve requested spacing policy", "unrelated cells are unchanged"),
        allowed_mutation_scope=("target_range",),
        known_false_positive_risks=("tasks that require preserving marker text",),
    ),
    LessonSpec(
        id="workbook_conditional_multi_column_sum",
        name="Workbook conditional multi-column sum",
        family="conditional_aggregation",
        modality="xlsx",
        trigger_terms=("sum", "total", "yes", "flag", "multiple columns", "sumifs", "criteria"),
        required_public_evidence=("criteria column", "value columns", "target range"),
        preconditions=("criteria values are public", "value columns are numeric or formula-compatible"),
        postconditions=("only requested value columns contribute", "criteria coverage is recorded"),
        allowed_mutation_scope=("target_range",),
    ),
    LessonSpec(
        id="workbook_unique_date_textjoin",
        name="Workbook unique date text join",
        family="date_formatting",
        modality="xlsx",
        trigger_terms=("unique", "date", "join", "textjoin", "combine", "format"),
        required_public_evidence=("date source range", "requested date format", "target cell"),
        preconditions=("source values parse as dates", "deduplication policy is public"),
        postconditions=("dates are unique", "output format matches requested display"),
        allowed_mutation_scope=("target_range",),
    ),
    LessonSpec(
        id="workbook_multi_criteria_lookup",
        name="Workbook multi-criteria lookup",
        family="lookup",
        modality="xlsx",
        trigger_terms=("lookup", "match", "criteria", "matrix", "row", "column", "value"),
        required_public_evidence=("lookup table", "criteria cells", "target range"),
        preconditions=("criteria columns or headers are identifiable", "lookup range is public"),
        postconditions=("selected value matches all public criteria", "lookup range covers nonblank table"),
        allowed_mutation_scope=("target_range",),
    ),
    LessonSpec(
        id="workbook_threshold_sequence_count",
        name="Workbook threshold sequence count",
        family="sequence_counting",
        modality="xlsx",
        trigger_terms=("threshold", "restart", "count", "sequence", "greater than", "less than"),
        required_public_evidence=("ordered source values", "threshold definition", "target range"),
        preconditions=("task defines sequence direction", "threshold comparison is public"),
        postconditions=("count restart policy is explicit", "numeric tolerance is bounded"),
        allowed_mutation_scope=("target_range",),
    ),
    LessonSpec(
        id="csv_normalized_key_join",
        name="CSV normalized key join",
        family="join",
        modality="csv",
        trigger_terms=("join", "merge", "match", "corresponding", "key", "normalize"),
        required_public_evidence=("left table", "right table", "candidate join keys"),
        preconditions=("normalization is public or lossless", "join cardinality is checked"),
        postconditions=("join coverage is reported", "row preservation follows task text"),
        allowed_mutation_scope=("generated_code", "output_csv"),
        known_false_positive_risks=("fuzzy matching without explicit public tolerance",),
    ),
    LessonSpec(
        id="csv_groupby_grain_preservation",
        name="CSV groupby grain preservation",
        family="aggregation",
        modality="csv",
        trigger_terms=("group", "aggregate", "sum", "average", "mean", "count", "pivot"),
        required_public_evidence=("group keys", "aggregation functions", "output schema"),
        preconditions=("aggregation grain is explicit or inferable from output schema",),
        postconditions=("one output row per requested grain", "non-aggregated columns are justified"),
        allowed_mutation_scope=("generated_code", "output_csv"),
    ),
    LessonSpec(
        id="csv_projection_order_hygiene",
        name="CSV projection and order hygiene",
        family="schema_projection",
        modality="csv",
        trigger_terms=("columns", "order", "output", "schema", "select", "project"),
        required_public_evidence=("requested output columns",),
        preconditions=("requested columns are public or derived by public rules",),
        postconditions=("helper columns are absent", "column order matches public request"),
        allowed_mutation_scope=("generated_code", "output_csv"),
    ),
)


def enabled_lesson_specs(
    *,
    modality: str | None = None,
    lesson_ids: set[str] | None = None,
) -> list[LessonSpec]:
    lessons = [lesson for lesson in BUILTIN_LESSONS if lesson.enabled]
    if modality:
        lessons = [lesson for lesson in lessons if lesson.modality == modality]
    if lesson_ids is not None:
        lessons = [lesson for lesson in lessons if lesson.id in lesson_ids]
    return lessons


def match_lessons(
    *,
    task_objective: str,
    modality: str | None = None,
    public_evidence: set[str] | None = None,
    min_score: float = 0.15,
) -> list[LessonMatch]:
    public_evidence = {_normalize_token(item) for item in (public_evidence or set())}
    matches: list[LessonMatch] = []
    for lesson in enabled_lesson_specs(modality=modality):
        matched_terms = tuple(term for term in lesson.trigger_terms if _contains_term(task_objective, term))
        if not matched_terms:
            continue
        score = len(matched_terms) / max(len(lesson.trigger_terms), 1)
        if score < min_score:
            continue
        missing = tuple(
            item
            for item in lesson.required_public_evidence
            if _normalize_token(item) not in public_evidence
        )
        matches.append(
            LessonMatch(
                lesson_id=lesson.id,
                score=score,
                matched_terms=matched_terms,
                missing_evidence=missing,
            )
        )
    return sorted(matches, key=lambda item: (-item.eligible, -item.score, item.lesson_id))


def lesson_registry_manifest() -> dict[str, Any]:
    return {
        "schema_version": "tableflow.sdk_lesson_registry.v1",
        "lesson_count": len(BUILTIN_LESSONS),
        "lessons": [lesson.to_dict() for lesson in BUILTIN_LESSONS],
    }


def write_lesson_registry_manifest(path: str | Path) -> None:
    Path(path).write_text(
        json.dumps(lesson_registry_manifest(), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def _contains_term(text: str, term: str) -> bool:
    normalized = text.lower()
    normalized_term = term.lower()
    if " " in normalized_term:
        return normalized_term in normalized
    return re.search(rf"\b{re.escape(normalized_term)}\b", normalized) is not None


def _normalize_token(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()
