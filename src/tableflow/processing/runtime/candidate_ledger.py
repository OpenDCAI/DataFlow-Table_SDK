"""Deterministic recovery ledger for completed Processing attempts.

The active model owns normal submission.  This outer ledger only resolves a
run containing several completed attempts: the latest eligible model
completion wins, while an earlier eligible attempt is retained solely when a
later attempt failed objectively.  It never ranks business semantics.
"""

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


def select_candidate_ledger(
    candidates: Iterable[PublicCandidate],
    task: PublicTaskEvidence,
    *,
    minimum_coverage: float = 0.0,
) -> CandidateLedgerDecision:
    """Choose the latest objectively eligible model completion.

    A later eligible attempt represents the model's newer explicit completion
    and therefore replaces the earlier attempt without a semantic score.  A
    later objectively failed attempt cannot erase the last eligible artifact;
    retaining it is interruption/failure recovery, not answer selection.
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
        previous = incumbent
        incumbent = evaluation
        events.append(
            CandidateLedgerEvent(
                candidate_id=evaluation.candidate_id,
                action="select" if previous is None else "replace",
                reason=(
                    "first_eligible_model_completion"
                    if previous is None
                    else "later_eligible_model_completion"
                ),
                incumbent_id=previous.candidate_id if previous else None,
            )
        )
    return CandidateLedgerDecision(
        selected_candidate_id=incumbent.candidate_id if incumbent else None,
        reason=(
            "model_completion_priority_with_objective_recovery"
            if incumbent
            else "no_eligible_executed_candidate"
        ),
        evaluations=evaluations,
        events=tuple(events),
    )
