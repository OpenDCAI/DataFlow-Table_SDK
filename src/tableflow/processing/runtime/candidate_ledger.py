"""Monotonic candidate ledger for all executed Processing attempts."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable

from .public_candidate_selector import (
    CandidateEvaluation,
    PublicCandidate,
    PublicTaskEvidence,
    evaluate_public_candidate,
)


@dataclass(frozen=True)
class CandidateLedgerEvent:
    candidate_id: str
    action: str
    reason: str
    incumbent_id: str | None = None


@dataclass(frozen=True)
class CandidateLedgerDecision:
    selected_candidate_id: str | None
    reason: str
    evaluations: tuple[CandidateEvaluation, ...] = ()
    events: tuple[CandidateLedgerEvent, ...] = field(default_factory=tuple)


def _scores(evaluation: CandidateEvaluation) -> dict[str, float]:
    return {item.dimension.value: evaluation.dimension_score(item.dimension) for item in evaluation.dimensions}


def _can_monotonically_replace(
    incumbent: CandidateEvaluation,
    challenger: CandidateEvaluation,
) -> tuple[bool, str]:
    if not challenger.eligible:
        return False, "challenger_has_hard_failure"
    if not incumbent.eligible:
        return True, "challenger_removes_hard_failure"
    incumbent_scores = _scores(incumbent)
    challenger_scores = _scores(challenger)
    dimensions = set(incumbent_scores) | set(challenger_scores)
    already_satisfied = {
        dimension for dimension in dimensions if incumbent_scores.get(dimension, 0.0) > 0.0
    }
    regressed = [
        dimension
        for dimension in already_satisfied
        if challenger_scores.get(dimension, 0.0) < incumbent_scores.get(dimension, 0.0)
    ]
    if regressed:
        return False, "would_regress_satisfied_evidence:" + ",".join(sorted(regressed))
    improved_dimensions = [
        dimension
        for dimension in dimensions
        if challenger_scores.get(dimension, 0.0) > incumbent_scores.get(dimension, 0.0)
    ]
    if improved_dimensions:
        return True, "improves_evidence:" + ",".join(sorted(improved_dimensions))
    if challenger.selectable and not incumbent.selectable:
        return True, "resolves_required_evidence"
    if challenger.coverage > incumbent.coverage and challenger.support_score >= incumbent.support_score:
        return True, "improves_coverage_without_regression"
    return False, "no_proven_improvement"


def select_candidate_ledger(
    candidates: Iterable[PublicCandidate],
    task: PublicTaskEvidence,
    *,
    minimum_coverage: float = 0.0,
) -> CandidateLedgerDecision:
    """Select across every attempt while preserving proven earlier success.

    Candidate order is attempt order. A later repair replaces the incumbent
    only when it does not weaken any already-passing evidence dimension and
    adds concrete support. This prevents a repair from destroying a good first
    artifact merely because it is newer.
    """

    candidate_tuple = tuple(candidates)
    ids = [candidate.candidate_id for candidate in candidate_tuple]
    if len(ids) != len(set(ids)):
        raise ValueError("candidate_id values must be unique")
    evaluations = tuple(
        evaluate_public_candidate(candidate, task, minimum_coverage=minimum_coverage)
        for candidate in candidate_tuple
    )
    events: list[CandidateLedgerEvent] = []
    incumbent: CandidateEvaluation | None = None
    for evaluation in evaluations:
        if not evaluation.eligible:
            events.append(
                CandidateLedgerEvent(
                    candidate_id=evaluation.candidate_id,
                    action="reject",
                    reason="hard_failure:" + ",".join(evaluation.hard_rejections),
                    incumbent_id=incumbent.candidate_id if incumbent else None,
                )
            )
            continue
        if incumbent is None:
            incumbent = evaluation
            events.append(
                CandidateLedgerEvent(
                    candidate_id=evaluation.candidate_id,
                    action="select",
                    reason="first_eligible_executed_candidate",
                )
            )
            continue
        replace, reason = _can_monotonically_replace(incumbent, evaluation)
        if replace:
            events.append(
                CandidateLedgerEvent(
                    candidate_id=evaluation.candidate_id,
                    action="replace",
                    reason=reason,
                    incumbent_id=incumbent.candidate_id,
                )
            )
            incumbent = evaluation
        else:
            events.append(
                CandidateLedgerEvent(
                    candidate_id=evaluation.candidate_id,
                    action="retain_incumbent",
                    reason=reason,
                    incumbent_id=incumbent.candidate_id,
                )
            )
    return CandidateLedgerDecision(
        selected_candidate_id=incumbent.candidate_id if incumbent else None,
        reason=("monotonic_public_evidence_selection" if incumbent else "no_eligible_executed_candidate"),
        evaluations=evaluations,
        events=tuple(events),
    )
