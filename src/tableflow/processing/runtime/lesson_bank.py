from __future__ import annotations

import json
import math
import os
import re
from collections import Counter
from dataclasses import asdict, dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable

import yaml

from .evidence_normalization import expand_public_evidence, missing_public_evidence


_PACKAGE_ROOT = Path(__file__).resolve().parents[2]
_DEFAULT_LESSON_DIR = _PACKAGE_ROOT / "memory" / "lessons"
DEFAULT_WORKER_LESSON_RESERVED_MATCHES = 3
DEFAULT_LESSON_MATCHES = 4


@dataclass(frozen=True)
class BankLesson:
    id: str
    title: str
    modality: str
    families: tuple[str, ...]
    trigger_terms: tuple[str, ...]
    prompt_lessons: tuple[str, ...]
    static_code_signals: tuple[str, ...] = ()
    execution_error_signals: tuple[str, ...] = ()
    public_report_signals: tuple[str, ...] = ()
    preflight_checks: tuple[str, ...] = ()
    repair_bias: tuple[str, ...] = ()
    required_public_evidence: tuple[str, ...] = ()
    deny_terms: tuple[str, ...] = ()
    allowed_mutation_scope: tuple[str, ...] = ()
    hygiene_rule_codes: tuple[str, ...] = ()
    required_subagents: tuple[str, ...] = ()
    source: str = "lesson_bank"
    enabled: bool = True
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class BankLessonMatch:
    lesson: BankLesson
    score: float
    matched_terms: tuple[str, ...]
    missing_evidence: tuple[str, ...]
    denied_by_terms: tuple[str, ...]

    @property
    def eligible(self) -> bool:
        return not self.missing_evidence and not self.denied_by_terms

    def to_prompt_item(self) -> dict[str, Any]:
        return {
            "lesson_id": self.lesson.id,
            "title": self.lesson.title,
            "modality": self.lesson.modality,
            "families": list(self.lesson.families),
            "eligible": self.eligible,
            "score": round(float(self.score), 4),
            "matched_terms": list(self.matched_terms),
            "missing_evidence": list(self.missing_evidence),
            "denied_by_terms": list(self.denied_by_terms),
            "allowed_mutation_scope": list(self.lesson.allowed_mutation_scope),
            "hygiene_rule_codes": list(self.lesson.hygiene_rule_codes),
            "static_code_signals": list(self.lesson.static_code_signals),
            "execution_error_signals": list(self.lesson.execution_error_signals),
            "public_report_signals": list(self.lesson.public_report_signals),
            "prompt_lessons": list(self.lesson.prompt_lessons) if self.eligible else [],
            "preflight_checks": list(self.lesson.preflight_checks) if self.eligible else [],
            "repair_bias": list(self.lesson.repair_bias) if self.eligible else [],
            "metadata": dict(self.lesson.metadata),
        }


def load_lesson_bank(*, reload: bool = False) -> list[BankLesson]:
    if reload:
        _load_lesson_bank_cached.cache_clear()
    return list(_load_lesson_bank_cached(_lesson_bank_path_key()))


@lru_cache(maxsize=8)
def _load_lesson_bank_cached(path_key: str) -> tuple[BankLesson, ...]:
    lessons: list[BankLesson] = []
    for path in _lesson_bank_paths(path_key):
        lessons.extend(_load_lesson_file(path))
    disabled = _env_csv("DF_PROCESSING_SDK_DISABLE_LESSONS")
    enabled_only = _env_csv("DF_PROCESSING_SDK_ENABLE_ONLY_LESSONS")
    if disabled:
        lessons = [lesson for lesson in lessons if lesson.id not in disabled]
    if enabled_only:
        lessons = [lesson for lesson in lessons if lesson.id in enabled_only]
    return tuple(lesson for lesson in lessons if lesson.enabled)


def match_bank_lessons(
    *,
    task_objective: str,
    modality: str | None = None,
    public_evidence: set[str] | None = None,
    generated_code: str = "",
    execution_error: str = "",
    public_report: str = "",
    min_score: float = 0.12,
    max_matches: int = 12,
) -> list[BankLessonMatch]:
    return match_lessons(
        load_lesson_bank(),
        task_objective=task_objective,
        modality=modality,
        public_evidence=public_evidence,
        generated_code=generated_code,
        execution_error=execution_error,
        public_report=public_report,
        min_score=min_score,
        max_matches=max_matches,
    )


def match_lessons(
    lessons: Iterable[BankLesson],
    *,
    task_objective: str,
    modality: str | None = None,
    public_evidence: set[str] | None = None,
    generated_code: str = "",
    execution_error: str = "",
    public_report: str = "",
    min_score: float = 0.12,
    max_matches: int = 12,
) -> list[BankLessonMatch]:
    evidence = expand_public_evidence(public_evidence or set())
    task_text = task_objective or ""
    code_text = generated_code or ""
    error_text = execution_error or ""
    report_text = public_report or ""

    # Phase B: Build BM25 corpus from all lesson doc texts
    lessons_list = list(lessons)
    corpus_docs = [_build_lesson_doc_text(lesson) for lesson in lessons_list]

    matches: list[BankLessonMatch] = []
    for i, lesson in enumerate(lessons_list):
        if modality and lesson.modality not in {modality, "any"}:
            continue
        matched_task = tuple(term for term in lesson.trigger_terms if _contains_term(task_text, term))
        matched_code = tuple(term for term in lesson.static_code_signals if _contains_term(code_text, term))
        matched_error = tuple(term for term in lesson.execution_error_signals if _contains_term(error_text, term))
        matched_report = tuple(term for term in lesson.public_report_signals if _contains_term(report_text, term))
        matched = matched_task + matched_code + matched_error + matched_report

        # Phase B: BM25 lexical similarity score (always computed, even with no keyword match)
        lesson_doc = corpus_docs[i]
        bm25 = _bm25_score(task_text, lesson_doc, corpus_docs)

        if not matched and bm25 < 0.5:
            continue  # No keyword match and very low BM25 → skip
        denied = tuple(term for term in lesson.deny_terms if _contains_term(task_text, term))
        missing = missing_public_evidence(lesson.required_public_evidence, evidence)
        denominator = len(lesson.trigger_terms)
        if code_text:
            denominator += len(lesson.static_code_signals)
        if error_text:
            denominator += len(lesson.execution_error_signals)
        if report_text:
            denominator += len(lesson.public_report_signals)
        denominator = max(denominator, 1)
        # Phase B: hybrid score = 0.5 * keyword_score + 0.5 * bm25_score (normalized)
        keyword_score = (
            len(matched_task)
            + 1.25 * len(matched_code)
            + 1.5 * len(matched_error)
            + 1.25 * len(matched_report)
        ) / denominator
        # Normalize BM25 to [0, 1] range (typical BM25 values are 0-20)
        bm25_normalized = min(bm25 / 10.0, 1.0)
        score = 0.5 * keyword_score + 0.5 * bm25_normalized
        if score < min_score:
            continue
        matches.append(
            BankLessonMatch(
                lesson=lesson,
                score=score,
                matched_terms=matched,
                missing_evidence=missing,
                denied_by_terms=denied,
            )
        )
    return _select_lesson_matches(matches, max_matches=max_matches)


def _select_lesson_matches(matches: list[BankLessonMatch], *, max_matches: int) -> list[BankLessonMatch]:
    ranked = sorted(matches, key=_match_sort_key)
    if max_matches <= 0:
        return []

    # A single slot is an explicit safety override: preserve the old critical
    # lesson behavior for the smallest possible prompt budget. With more room,
    # lexical/public evidence and operation-family coverage are stronger
    # signals than a generic BM25 tie-breaker. This prevents an unrelated
    # critical lesson from evicting a directly evidenced join, aggregation, or
    # projection lesson.
    if max_matches > 1:
        eligible = [match for match in ranked if match.eligible]
        anchored = sorted(
            [match for match in eligible if match.matched_terms],
            key=lambda match: (
                -len(match.matched_terms),
                -float(match.score),
                -_initial_prompt_priority_rank(match.lesson),
                match.lesson.id,
            ),
        )
        selected: list[BankLessonMatch] = []
        covered_families: set[str] = set()

        # A critical lesson with direct public/code/report evidence is an
        # explicit safety anchor. Generic critical lessons with only lexical
        # similarity stay in the fallback pool and cannot crowd out evidenced
        # operation families.
        critical_anchors = [
            match
            for match in anchored
            if _initial_prompt_priority_rank(match.lesson) >= 4
        ]
        for match in critical_anchors:
            if len(selected) >= max_matches:
                break
            selected.append(match)
            covered_families.update(match.lesson.families)

        for match in anchored:
            if len(selected) >= max_matches:
                break
            if match.lesson.id in {item.lesson.id for item in selected}:
                continue
            families = set(match.lesson.families)
            if not selected or families - covered_families:
                selected.append(match)
                covered_families.update(families)

        fill_candidates = sorted(
            eligible,
            key=lambda match: (
                -float(match.score),
                -len(match.matched_terms),
                -_initial_prompt_priority_rank(match.lesson),
                match.lesson.id,
            ),
        )
        selected_ids = {match.lesson.id for match in selected}
        for match in fill_candidates:
            if len(selected) >= max_matches:
                break
            if match.lesson.id in selected_ids:
                continue
            selected.append(match)
            selected_ids.add(match.lesson.id)

        # If public evidence is sparse, retain critical lessons as fallback
        # metadata after evidence-anchored candidates have filled the slots.
        for match in ranked:
            if len(selected) >= max_matches:
                break
            if match.lesson.id in selected_ids:
                continue
            selected.append(match)
            selected_ids.add(match.lesson.id)

        denied_candidates = [match for match in ranked if match.denied_by_terms]
        protected_ids = {match.lesson.id for match in selected if match.denied_by_terms}
        for candidate in denied_candidates:
            if candidate.lesson.id in protected_ids:
                continue
            if len(selected) < max_matches:
                selected.append(candidate)
            else:
                replace_at = next(
                    (
                        index
                        for index in range(len(selected) - 1, -1, -1)
                        if not selected[index].denied_by_terms
                    ),
                    None,
                )
                if replace_at is None:
                    break
                selected[replace_at] = candidate
            protected_ids.add(candidate.lesson.id)
        return selected[:max_matches]

    reserved = max(0, _env_int("DF_PROCESSING_SDK_WORKER_LESSON_RESERVED_MATCHES", DEFAULT_WORKER_LESSON_RESERVED_MATCHES))
    reserved = min(reserved, max_matches)
    priority_matches = [
        match
        for match in ranked
        if match.eligible and _initial_prompt_priority_rank(match.lesson) > 0
    ][:max_matches]
    priority_ids = {match.lesson.id for match in priority_matches}
    remaining_budget = max(0, max_matches - len(priority_matches))
    worker_matches = [
        match
        for match in ranked
        if match.lesson.id not in priority_ids and match.eligible and _is_worker_review_lesson(match.lesson)
    ][: min(reserved, remaining_budget)]
    selected_ids = priority_ids | {match.lesson.id for match in worker_matches}
    selected = priority_matches + worker_matches + [
        match
        for match in ranked
        if match.lesson.id not in selected_ids
    ]
    selected = selected[:max_matches]

    # Keep explicit deny-term candidates visible for audit. They must never
    # enter prompt text, but dropping them before recall hides a useful safety
    # signal and makes an unsafe broad instruction look like no match at all.
    denied_candidates = [match for match in ranked if match.denied_by_terms]
    protected_ids = {
        match.lesson.id for match in selected if match.denied_by_terms
    }
    for candidate in denied_candidates:
        if candidate.lesson.id in protected_ids:
            continue
        if len(selected) < max_matches:
            selected.append(candidate)
        else:
            replace_at = next(
                (
                    index
                    for index in range(len(selected) - 1, -1, -1)
                    if not selected[index].denied_by_terms
                ),
                None,
            )
            if replace_at is None:
                break
            selected[replace_at] = candidate
        protected_ids.add(candidate.lesson.id)
    return selected[:max_matches]


def _match_sort_key(match: BankLessonMatch) -> tuple[Any, ...]:
    return (
        -int(match.eligible),
        -_initial_prompt_priority_rank(match.lesson),
        -float(match.score),
        match.lesson.id,
    )


def _initial_prompt_priority_rank(lesson: BankLesson) -> int:
    priority = str((lesson.metadata or {}).get("initial_prompt_priority") or "").strip().lower()
    return {
        "critical": 4,
        "always": 4,
        "high": 3,
        "medium": 2,
        "normal": 1,
    }.get(priority, 0)


def _is_worker_review_lesson(lesson: BankLesson) -> bool:
    source = str(lesson.source or "").lower()
    lesson_type = str((lesson.metadata or {}).get("lesson_type") or "").lower()
    return source.startswith("worker") or source in {"worker_review"} or "worker" in lesson_type


def build_lesson_bank_context(
    *,
    task_objective: str,
    modality: str | None,
    public_evidence: set[str] | None = None,
    generated_code: str = "",
    execution_error: str = "",
    public_report: str = "",
    max_matches: int = DEFAULT_LESSON_MATCHES,
) -> dict[str, Any]:
    matches = match_bank_lessons(
        task_objective=task_objective,
        modality=modality,
        public_evidence=public_evidence or set(),
        generated_code=generated_code,
        execution_error=execution_error,
        public_report=public_report,
        max_matches=max_matches,
    )
    eligible = [match for match in matches if match.eligible]
    return {
        "schema_version": "dataflow.sdk_lesson_bank_context.v1",
        "modality": modality or "",
        "selected_lessons": [match.to_prompt_item() for match in matches],
        "prompt_lessons": _dedupe(
            item
            for match in eligible
            for item in match.lesson.prompt_lessons
        ),
        "preflight_checks": _dedupe(
            item
            for match in eligible
            for item in match.lesson.preflight_checks
        ),
        "repair_bias": _dedupe(
            item
            for match in eligible
            for item in match.lesson.repair_bias
        ),
        "hygiene_rule_codes": _dedupe(
            item
            for match in eligible
            for item in match.lesson.hygiene_rule_codes
        ),
        "allowed_mutation_scopes": _dedupe(
            item
            for match in eligible
            for item in match.lesson.allowed_mutation_scope
        ),
        "required_subagents": _dedupe(
            item
            for match in eligible
            for item in match.lesson.required_subagents
        ),
        "runtime_policy": [
            "lessons are reusable experience, not task-id fallbacks",
            "apply a lesson only when it is eligible and its public evidence is present",
            "do not use expected values, gold answers, hidden evaluator output, or benchmark-specific constants",
            "use allowed mutation scope to keep repair bounded",
            "if a deny term matches, skip the lesson and collect more public evidence",
        ],
    }


def lesson_bank_manifest() -> dict[str, Any]:
    lessons = load_lesson_bank()
    return {
        "schema_version": "dataflow.sdk_lesson_bank.v1",
        "lesson_count": len(lessons),
        "source_paths": [str(path) for path in _lesson_bank_paths(_lesson_bank_path_key())],
        "selection_policy": {
            "max_matches_default": DEFAULT_LESSON_MATCHES,
            "worker_lesson_reserved_matches": _env_int(
                "DF_PROCESSING_SDK_WORKER_LESSON_RESERVED_MATCHES",
                DEFAULT_WORKER_LESSON_RESERVED_MATCHES,
            ),
            "worker_lesson_reserved_policy": "eligible worker-reviewed lessons reserve prompt-memory slots before generic lesson fill",
        },
        "lessons": [lesson.to_dict() for lesson in lessons],
    }


def write_lesson_bank_manifest(path: str | Path) -> None:
    Path(path).write_text(
        json.dumps(lesson_bank_manifest(), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def _load_lesson_file(path: Path) -> list[BankLesson]:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    if not data:
        return []
    raw_lessons = data.get("lessons", data) if isinstance(data, dict) else data
    if not isinstance(raw_lessons, list):
        return []
    lessons: list[BankLesson] = []
    for raw in raw_lessons:
        if not isinstance(raw, dict):
            continue
        lesson = lesson_from_dict(raw, source=path.name)
        if lesson is not None:
            lessons.append(lesson)
    return lessons


def lesson_from_dict(raw: dict[str, Any], *, source: str = "lesson_bank") -> BankLesson | None:
    lesson_id = str(raw.get("id") or "").strip()
    if not lesson_id:
        return None
    return BankLesson(
        id=lesson_id,
        title=str(raw.get("title") or lesson_id).strip(),
        modality=str(raw.get("modality") or "any").strip(),
        families=_tuple(raw.get("families") or raw.get("family")),
        trigger_terms=_tuple(raw.get("trigger_terms")),
        prompt_lessons=_tuple(raw.get("prompt_lessons") or raw.get("lessons")),
        static_code_signals=_tuple(raw.get("static_code_signals")),
        execution_error_signals=_tuple(raw.get("execution_error_signals")),
        public_report_signals=_tuple(raw.get("public_report_signals")),
        preflight_checks=_tuple(raw.get("preflight_checks")),
        repair_bias=_tuple(raw.get("repair_bias")),
        required_public_evidence=_tuple(raw.get("required_public_evidence")),
        deny_terms=_tuple(raw.get("deny_terms")),
        allowed_mutation_scope=_tuple(raw.get("allowed_mutation_scope")),
        hygiene_rule_codes=_tuple(raw.get("hygiene_rule_codes")),
        required_subagents=_tuple(raw.get("required_subagents")),
        source=str(raw.get("source") or source),
        enabled=bool(raw.get("enabled", True)),
        metadata=dict(raw.get("metadata") or {}),
    )


def _lesson_bank_paths(path_key: str) -> list[Path]:
    paths: list[Path] = []
    if _DEFAULT_LESSON_DIR.exists():
        paths.extend(sorted(_DEFAULT_LESSON_DIR.glob("*.yaml")))
        paths.extend(sorted(_DEFAULT_LESSON_DIR.glob("*.yml")))
    for raw_path in [item for item in path_key.split(os.pathsep) if item.strip()]:
        path = Path(raw_path).expanduser()
        if path.is_dir():
            paths.extend(sorted(path.glob("*.yaml")))
            paths.extend(sorted(path.glob("*.yml")))
        elif path.exists():
            paths.append(path)
    seen: set[Path] = set()
    unique: list[Path] = []
    for path in paths:
        resolved = path.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        unique.append(path)
    return unique


def _lesson_bank_path_key() -> str:
    return os.getenv("DF_PROCESSING_SDK_LESSON_BANK_PATH", "").strip()


def _env_csv(name: str) -> set[str]:
    value = os.getenv(name, "").strip()
    return {item.strip() for item in value.split(",") if item.strip()}


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        return default


def _tuple(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,) if value.strip() else ()
    if isinstance(value, Iterable):
        return tuple(str(item).strip() for item in value if str(item).strip())
    return (str(value).strip(),)


# ---------------------------------------------------------------------------
# Phase B: BM25 lexical similarity for hybrid lesson retrieval
# ---------------------------------------------------------------------------


def _tokenize(text: str) -> list[str]:
    """Tokenize text into lowercase alphanumeric tokens for BM25 indexing."""
    return re.findall(r"[a-z0-9_]+", text.lower())


def _bm25_score(
    query_text: str,
    doc_text: str,
    corpus_docs: list[str],
    *,
    k1: float = 1.2,
    b: float = 0.75,
) -> float:
    """Compute BM25 score for a single document against a query.

    Uses pure Python with no external dependencies. Corpus documents are used
    to compute IDF statistics.

    Args:
        query_text: The search query (task objective).
        doc_text: The document being scored (lesson text).
        corpus_docs: All documents in the corpus (all lesson texts).
        k1: Term frequency saturation parameter.
        b: Length normalization parameter.
    """
    query_tokens = _tokenize(query_text)
    doc_tokens = _tokenize(doc_text)
    if not query_tokens or not doc_tokens:
        return 0.0

    # Corpus statistics
    doc_count = len(corpus_docs)
    avg_dl = sum(len(_tokenize(d)) for d in corpus_docs) / max(doc_count, 1)
    doc_len = len(doc_tokens)
    doc_term_freq = Counter(doc_tokens)

    # IDF for each query term
    score = 0.0
    for term in set(query_tokens):
        tf = doc_term_freq.get(term, 0)
        if tf == 0:
            continue
        # Document frequency: how many docs contain this term
        df = sum(1 for d in corpus_docs if term in _tokenize(d))
        idf = math.log((doc_count - df + 0.5) / (df + 0.5) + 1.0)
        # BM25 term score with length normalization
        numerator = tf * (k1 + 1.0)
        denominator = tf + k1 * (1.0 - b + b * (doc_len / max(avg_dl, 1.0)))
        score += idf * numerator / denominator

    return score


def _build_lesson_doc_text(lesson: BankLesson) -> str:
    """Build a searchable document text from a lesson's fields."""
    parts: list[str] = [lesson.title]
    parts.extend(lesson.trigger_terms)
    parts.extend(lesson.prompt_lessons)
    return " ".join(parts)


def _contains_term(text: str, term: str) -> bool:
    normalized = text.lower()
    normalized_term = term.lower().strip()
    if not normalized_term:
        return False
    if re.search(r"[^a-z0-9_ ]", normalized_term):
        return normalized_term in normalized
    if " " in normalized_term:
        return normalized_term in normalized
    return re.search(rf"\b{re.escape(normalized_term)}\b", normalized) is not None


def _normalize(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(text).lower()).strip()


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
