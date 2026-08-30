"""Select an executed table candidate using public evidence only.

The selector consumes a deliberately narrow, normalized evidence surface. It
does not accept benchmark metadata or arbitrary report dictionaries. Callers
must lower task contracts, input profiles, and validator reports into the
types in this module before selection.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Iterable

from .evidence_policy import (
    EvidenceClaim as AuthorityClaim,
    EvidencePhase as AuthorityPhase,
    EvidenceSource as AuthoritySource,
)


class CandidateOrigin(str, Enum):
    INCREMENTAL = "incremental"
    MONOLITHIC = "monolithic"


class EvidenceDimension(str, Enum):
    ARTIFACT = "artifact"
    PLAN_CONFORMANCE = "plan_conformance"
    SCHEMA = "schema"
    ROWSET = "rowset"
    CARDINALITY = "cardinality"
    AGGREGATION = "aggregation"
    VALUE_SEMANTICS = "value_semantics"
    ORDERING = "ordering"
    LINEAGE = "lineage"
    WORKBOOK_PRESERVATION = "workbook_preservation"


class EvidenceStatus(str, Enum):
    PASS = "pass"
    FAIL = "fail"
    UNKNOWN = "unknown"
    NOT_APPLICABLE = "not_applicable"


class EvidenceConfidence(str, Enum):
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"

    @property
    def weight(self) -> float:
        return {
            EvidenceConfidence.HIGH: 1.0,
            EvidenceConfidence.MEDIUM: 0.7,
            EvidenceConfidence.LOW: 0.4,
        }[self]


class SelectionStatus(str, Enum):
    SELECTED = "selected"
    ABSTAIN = "abstain"


_DIMENSION_ORDER = tuple(EvidenceDimension)

_OPERATION_ALIASES = {
    "group_by": "groupby",
    "group": "groupby",
    "merge_tables": "merge",
    "join_tables": "join",
    "concat_rows": "append",
    "union": "append",
    "order": "sort",
    "rank": "sort",
    "select": "project",
    "reorder_columns": "project",
    "map_values": "map",
    "fill_missing": "fill",
}

_OPERATION_DIMENSIONS = {
    "join": {
        EvidenceDimension.SCHEMA,
        EvidenceDimension.ROWSET,
        EvidenceDimension.CARDINALITY,
        EvidenceDimension.LINEAGE,
    },
    "merge": {
        EvidenceDimension.SCHEMA,
        EvidenceDimension.ROWSET,
        EvidenceDimension.CARDINALITY,
        EvidenceDimension.LINEAGE,
    },
    "aggregate": {
        EvidenceDimension.SCHEMA,
        EvidenceDimension.ROWSET,
        EvidenceDimension.AGGREGATION,
    },
    "groupby": {
        EvidenceDimension.SCHEMA,
        EvidenceDimension.ROWSET,
        EvidenceDimension.AGGREGATION,
    },
    "pivot": {
        EvidenceDimension.SCHEMA,
        EvidenceDimension.ROWSET,
        EvidenceDimension.AGGREGATION,
    },
    "filter": {EvidenceDimension.ROWSET, EvidenceDimension.VALUE_SEMANTICS},
    "deduplicate": {EvidenceDimension.ROWSET, EvidenceDimension.VALUE_SEMANTICS},
    "append": {
        EvidenceDimension.SCHEMA,
        EvidenceDimension.ROWSET,
        EvidenceDimension.LINEAGE,
    },
    "derive": {
        EvidenceDimension.SCHEMA,
        EvidenceDimension.VALUE_SEMANTICS,
        EvidenceDimension.LINEAGE,
    },
    "transform": {
        EvidenceDimension.SCHEMA,
        EvidenceDimension.VALUE_SEMANTICS,
        EvidenceDimension.LINEAGE,
    },
    "normalize": {EvidenceDimension.VALUE_SEMANTICS, EvidenceDimension.LINEAGE},
    "map": {EvidenceDimension.VALUE_SEMANTICS, EvidenceDimension.LINEAGE},
    "fill": {EvidenceDimension.VALUE_SEMANTICS, EvidenceDimension.LINEAGE},
    "split": {
        EvidenceDimension.SCHEMA,
        EvidenceDimension.VALUE_SEMANTICS,
        EvidenceDimension.LINEAGE,
    },
    "combine": {
        EvidenceDimension.SCHEMA,
        EvidenceDimension.VALUE_SEMANTICS,
        EvidenceDimension.LINEAGE,
    },
    "sort": {EvidenceDimension.ORDERING, EvidenceDimension.ROWSET},
    "top_k": {
        EvidenceDimension.ORDERING,
        EvidenceDimension.ROWSET,
        EvidenceDimension.VALUE_SEMANTICS,
    },
    "project": {EvidenceDimension.SCHEMA, EvidenceDimension.LINEAGE},
}

_OPERATION_CRITICAL_DIMENSIONS = {
    "join": {EvidenceDimension.ROWSET, EvidenceDimension.CARDINALITY, EvidenceDimension.LINEAGE},
    "merge": {EvidenceDimension.ROWSET, EvidenceDimension.CARDINALITY, EvidenceDimension.LINEAGE},
    "aggregate": {EvidenceDimension.ROWSET, EvidenceDimension.AGGREGATION},
    "groupby": {EvidenceDimension.ROWSET, EvidenceDimension.AGGREGATION},
    "pivot": {EvidenceDimension.ROWSET, EvidenceDimension.AGGREGATION},
    "filter": {EvidenceDimension.ROWSET, EvidenceDimension.VALUE_SEMANTICS},
    "deduplicate": {EvidenceDimension.ROWSET, EvidenceDimension.VALUE_SEMANTICS},
    "append": {EvidenceDimension.ROWSET, EvidenceDimension.LINEAGE},
    "derive": {EvidenceDimension.VALUE_SEMANTICS},
    "transform": {EvidenceDimension.VALUE_SEMANTICS},
    "normalize": {EvidenceDimension.VALUE_SEMANTICS},
    "map": {EvidenceDimension.VALUE_SEMANTICS},
    "fill": {EvidenceDimension.VALUE_SEMANTICS},
    "split": {EvidenceDimension.VALUE_SEMANTICS, EvidenceDimension.LINEAGE},
    "combine": {EvidenceDimension.VALUE_SEMANTICS, EvidenceDimension.LINEAGE},
    "sort": {EvidenceDimension.ORDERING},
    "top_k": {EvidenceDimension.ORDERING, EvidenceDimension.ROWSET},
}


def _ordered_dimensions(dimensions: Iterable[EvidenceDimension]) -> tuple[EvidenceDimension, ...]:
    values = set(dimensions)
    return tuple(item for item in _DIMENSION_ORDER if item in values)


def _normalize_operation(operation: str) -> str:
    normalized = str(operation).strip().casefold().replace("-", "_").replace(" ", "_")
    return _OPERATION_ALIASES.get(normalized, normalized)


@dataclass(frozen=True)
class PublicTaskEvidence:
    """Normalized facts derived only from the public contract and profiles."""

    modality: str = "csv"
    operations: tuple[str, ...] = ()
    explicit_output_schema: bool = False
    explicit_rowset_contract: bool = False
    explicit_cardinality_contract: bool = False
    explicit_value_constraints: bool = False
    explicit_ordering: bool = False
    workbook_target_range: bool = False
    preserve_workbook_outside_target: bool = False

    def __post_init__(self) -> None:
        modality = str(self.modality).strip().casefold()
        if modality in {"xlsx", "xlsm", "excel"}:
            modality = "workbook"
        if modality not in {"csv", "table", "workbook"}:
            raise ValueError(f"unsupported public modality: {self.modality}")
        operations = tuple(dict.fromkeys(_normalize_operation(item) for item in self.operations if str(item).strip()))
        object.__setattr__(self, "modality", modality)
        object.__setattr__(self, "operations", operations)


@dataclass(frozen=True)
class PublicExecutionEvidence:
    """Execution and artifact facts that are safe to expose to selection."""

    execution_ok: bool
    output_present: bool
    output_readable: bool = True
    output_within_directory: bool = True
    input_unchanged: bool = True
    modality_matches: bool = True


@dataclass(frozen=True)
class EvidenceClaim:
    dimension: EvidenceDimension
    status: EvidenceStatus
    confidence: EvidenceConfidence = EvidenceConfidence.HIGH
    source: str = ""
    code: str = ""
    evidence_summary: str = ""
    blocking: bool = False
    evidence_source: AuthoritySource = AuthoritySource.MODEL_GROUNDED_PROPOSAL
    directly_observed: bool = False
    binds_explicit_constraint: bool = False
    safety_impact: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "dimension", EvidenceDimension(self.dimension))
        object.__setattr__(self, "status", EvidenceStatus(self.status))
        object.__setattr__(self, "confidence", EvidenceConfidence(self.confidence))
        object.__setattr__(self, "evidence_source", AuthoritySource(self.evidence_source))
        if self.blocking and self.status is not EvidenceStatus.FAIL:
            raise ValueError("only a failed evidence claim can be blocking")


@dataclass(frozen=True)
class PublicCandidate:
    candidate_id: str
    origin: CandidateOrigin
    execution: PublicExecutionEvidence
    claims: tuple[EvidenceClaim, ...] = ()
    output_fingerprint: str = ""
    plan_conformance_valid: bool = True
    semantic_risk_valid: bool = True
    public_checks_valid: bool = True
    public_provenance_only: bool = True

    def __post_init__(self) -> None:
        candidate_id = str(self.candidate_id).strip()
        if not candidate_id:
            raise ValueError("candidate_id must be non-empty")
        object.__setattr__(self, "candidate_id", candidate_id)
        object.__setattr__(self, "origin", CandidateOrigin(self.origin))
        object.__setattr__(self, "claims", tuple(self.claims))
        object.__setattr__(self, "output_fingerprint", str(self.output_fingerprint).strip())


@dataclass(frozen=True)
class DimensionEvaluation:
    dimension: EvidenceDimension
    status: str
    confidence: float
    sources: tuple[str, ...] = ()


@dataclass(frozen=True)
class CandidateEvaluation:
    candidate_id: str
    origin: CandidateOrigin
    required_dimensions: tuple[EvidenceDimension, ...]
    critical_dimensions: tuple[EvidenceDimension, ...]
    dimensions: tuple[DimensionEvaluation, ...]
    hard_rejections: tuple[str, ...]
    unresolved_dimensions: tuple[EvidenceDimension, ...]
    coverage: float
    support_score: float
    eligible: bool
    selectable: bool

    def dimension_score(self, dimension: EvidenceDimension) -> float:
        for item in self.dimensions:
            if item.dimension is dimension:
                if item.status == EvidenceStatus.PASS.value:
                    return item.confidence
                if item.status == EvidenceStatus.FAIL.value:
                    return -item.confidence
                return 0.0
        return 0.0


@dataclass(frozen=True)
class PublicSelectionDecision:
    status: SelectionStatus
    selected_candidate_id: str | None
    reason: str
    evaluations: tuple[CandidateEvaluation, ...] = field(default_factory=tuple)
    identical_output: bool = False


def required_dimensions(task: PublicTaskEvidence) -> tuple[EvidenceDimension, ...]:
    required = {
        EvidenceDimension.ARTIFACT,
        EvidenceDimension.SCHEMA,
    }
    for operation in task.operations:
        required.update(_OPERATION_DIMENSIONS.get(operation, ()))
    if task.explicit_rowset_contract:
        required.add(EvidenceDimension.ROWSET)
    if task.explicit_cardinality_contract:
        required.add(EvidenceDimension.CARDINALITY)
    if task.explicit_value_constraints:
        required.add(EvidenceDimension.VALUE_SEMANTICS)
    if task.explicit_ordering:
        required.add(EvidenceDimension.ORDERING)
    if task.modality == "workbook" or task.workbook_target_range or task.preserve_workbook_outside_target:
        required.add(EvidenceDimension.WORKBOOK_PRESERVATION)
    return _ordered_dimensions(required)


def critical_dimensions(task: PublicTaskEvidence) -> tuple[EvidenceDimension, ...]:
    critical = {EvidenceDimension.ARTIFACT}
    for operation in task.operations:
        critical.update(_OPERATION_CRITICAL_DIMENSIONS.get(operation, ()))
    if task.explicit_output_schema:
        critical.add(EvidenceDimension.SCHEMA)
    if task.explicit_rowset_contract:
        critical.add(EvidenceDimension.ROWSET)
    if task.explicit_cardinality_contract:
        critical.add(EvidenceDimension.CARDINALITY)
    if task.explicit_value_constraints:
        critical.add(EvidenceDimension.VALUE_SEMANTICS)
    if task.explicit_ordering:
        critical.add(EvidenceDimension.ORDERING)
    if task.modality == "workbook" or task.workbook_target_range or task.preserve_workbook_outside_target:
        critical.add(EvidenceDimension.WORKBOOK_PRESERVATION)
    return _ordered_dimensions(critical)


def _hard_rejections(candidate: PublicCandidate) -> list[str]:
    execution = candidate.execution
    rejected: list[str] = []
    checks = (
        (not candidate.public_provenance_only, "non_public_provenance"),
        (not execution.execution_ok, "execution_failed"),
        (not execution.output_present, "output_missing"),
        (not execution.output_readable, "output_unreadable"),
        (not execution.output_within_directory, "output_outside_directory"),
        (not execution.input_unchanged, "input_mutated"),
        (not execution.modality_matches, "output_modality_mismatch"),
    )
    rejected.extend(code for applies, code in checks if applies)
    for claim in candidate.claims:
        authority = AuthorityClaim(
            code=claim.code or claim.source or "candidate_evidence_failure",
            source=claim.evidence_source,
            phase=AuthorityPhase.CANDIDATE_SELECTION,
            failed=claim.status is EvidenceStatus.FAIL,
            directly_observed=claim.directly_observed,
            binds_explicit_constraint=claim.binds_explicit_constraint,
            safety_impact=claim.safety_impact,
            message=claim.evidence_summary,
        )
        if authority.is_hard_failure:
            rejected.append(f"evidence_failed:{claim.dimension.value}:{claim.code or claim.source or 'unspecified'}")
    return list(dict.fromkeys(rejected))


def _dimension_evaluation(
    dimension: EvidenceDimension,
    claims: Iterable[EvidenceClaim],
) -> DimensionEvaluation:
    applicable = [
        claim
        for claim in claims
        if claim.dimension is dimension
        and claim.status is not EvidenceStatus.NOT_APPLICABLE
        and claim.evidence_source is not AuthoritySource.HEURISTIC_HYPOTHESIS
        and not (
            claim.evidence_source is AuthoritySource.MODEL_GROUNDED_PROPOSAL
            and claim.status is EvidenceStatus.PASS
        )
    ]
    sources = tuple(dict.fromkeys(claim.source for claim in applicable if claim.source))
    failed = [claim for claim in applicable if claim.status is EvidenceStatus.FAIL]
    if failed:
        return DimensionEvaluation(
            dimension=dimension,
            status=EvidenceStatus.FAIL.value,
            confidence=max(claim.confidence.weight for claim in failed),
            sources=sources,
        )
    passed = [claim for claim in applicable if claim.status is EvidenceStatus.PASS]
    if passed:
        return DimensionEvaluation(
            dimension=dimension,
            status=EvidenceStatus.PASS.value,
            confidence=max(claim.confidence.weight for claim in passed),
            sources=sources,
        )
    return DimensionEvaluation(
        dimension=dimension,
        status=EvidenceStatus.UNKNOWN.value,
        confidence=0.0,
        sources=sources,
    )


def evaluate_public_candidate(
    candidate: PublicCandidate,
    task: PublicTaskEvidence,
    *,
    minimum_coverage: float = 0.7,
) -> CandidateEvaluation:
    if not 0.0 <= minimum_coverage <= 1.0:
        raise ValueError("minimum_coverage must be between 0 and 1")
    required = required_dimensions(task)
    critical = critical_dimensions(task)
    synthetic = (
        EvidenceClaim(
            EvidenceDimension.ARTIFACT,
            EvidenceStatus.PASS,
            source="public_execution_evidence",
            evidence_source=AuthoritySource.EXECUTION_FACT,
            directly_observed=True,
        ),
    )
    dimensions = tuple(
        _dimension_evaluation(dimension, (*synthetic, *candidate.claims))
        for dimension in required
    )
    passed = {item.dimension for item in dimensions if item.status == EvidenceStatus.PASS.value}
    unresolved = _ordered_dimensions(set(required) - passed)
    coverage = len(passed) / len(required) if required else 1.0
    support = sum(
        item.confidence for item in dimensions if item.status == EvidenceStatus.PASS.value
    ) / len(required) if required else 1.0
    hard_rejections = tuple(_hard_rejections(candidate))
    eligible = not hard_rejections
    critical_resolved = set(critical).issubset(passed)
    selectable = eligible and critical_resolved and coverage >= minimum_coverage
    return CandidateEvaluation(
        candidate_id=candidate.candidate_id,
        origin=candidate.origin,
        required_dimensions=required,
        critical_dimensions=critical,
        dimensions=dimensions,
        hard_rejections=hard_rejections,
        unresolved_dimensions=unresolved,
        coverage=round(coverage, 6),
        support_score=round(support, 6),
        eligible=eligible,
        selectable=selectable,
    )


def pareto_dominates(left: CandidateEvaluation, right: CandidateEvaluation) -> bool:
    if not left.selectable or not right.selectable:
        return False
    dimensions = tuple(dict.fromkeys((*left.required_dimensions, *right.required_dimensions)))
    left_scores = [left.dimension_score(item) for item in dimensions]
    right_scores = [right.dimension_score(item) for item in dimensions]
    no_worse = all(left_score >= right_score for left_score, right_score in zip(left_scores, right_scores))
    strictly_better = any(left_score > right_score for left_score, right_score in zip(left_scores, right_scores))
    return no_worse and strictly_better


def _identical_output_choice(
    candidates: tuple[PublicCandidate, ...],
    selectable_ids: set[str],
) -> PublicCandidate:
    selectable = [candidate for candidate in candidates if candidate.candidate_id in selectable_ids]
    return min(
        selectable,
        key=lambda item: (
            0 if item.origin is CandidateOrigin.INCREMENTAL else 1,
            item.candidate_id,
        ),
    )


def select_public_candidate(
    candidates: Iterable[PublicCandidate],
    task: PublicTaskEvidence,
    *,
    minimum_coverage: float = 0.7,
) -> PublicSelectionDecision:
    candidate_tuple = tuple(candidates)
    candidate_ids = [item.candidate_id for item in candidate_tuple]
    if len(candidate_ids) != len(set(candidate_ids)):
        raise ValueError("candidate_id values must be unique")
    evaluations = tuple(
        evaluate_public_candidate(candidate, task, minimum_coverage=minimum_coverage)
        for candidate in candidate_tuple
    )
    selectable = [item for item in evaluations if item.selectable]
    if not selectable:
        return PublicSelectionDecision(
            SelectionStatus.ABSTAIN,
            None,
            "no_candidate_satisfies_public_evidence",
            evaluations,
        )
    if len(selectable) == 1:
        return PublicSelectionDecision(
            SelectionStatus.SELECTED,
            selectable[0].candidate_id,
            "only_publicly_supported_candidate",
            evaluations,
        )

    by_id = {item.candidate_id: item for item in candidate_tuple}
    fingerprints = {by_id[item.candidate_id].output_fingerprint for item in selectable}
    identical_output = len(fingerprints) == 1 and "" not in fingerprints
    if identical_output:
        selected = _identical_output_choice(candidate_tuple, {item.candidate_id for item in selectable})
        return PublicSelectionDecision(
            SelectionStatus.SELECTED,
            selected.candidate_id,
            "identical_public_output_prefer_incremental",
            evaluations,
            identical_output=True,
        )

    left, right = selectable
    if pareto_dominates(left, right):
        return PublicSelectionDecision(
            SelectionStatus.SELECTED,
            left.candidate_id,
            "public_evidence_pareto_dominance",
            evaluations,
        )
    if pareto_dominates(right, left):
        return PublicSelectionDecision(
            SelectionStatus.SELECTED,
            right.candidate_id,
            "public_evidence_pareto_dominance",
            evaluations,
        )
    return PublicSelectionDecision(
        SelectionStatus.ABSTAIN,
        None,
        "non_identical_outputs_without_public_evidence_dominance",
        evaluations,
    )


__all__ = [
    "CandidateEvaluation",
    "CandidateOrigin",
    "DimensionEvaluation",
    "EvidenceClaim",
    "EvidenceConfidence",
    "EvidenceDimension",
    "EvidenceStatus",
    "PublicCandidate",
    "PublicExecutionEvidence",
    "PublicSelectionDecision",
    "PublicTaskEvidence",
    "SelectionStatus",
    "critical_dimensions",
    "evaluate_public_candidate",
    "pareto_dominates",
    "required_dimensions",
    "select_public_candidate",
]
