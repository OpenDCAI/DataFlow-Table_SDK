"""Authority policy for Processing runtime evidence.

The Processing runtime receives facts and hypotheses from very different
sources: operating-system safety checks, executed artifact diffs, literal
public instructions, workbook structure, model proposals, and deterministic
heuristics.  They must not all have permission to reject an otherwise valid
candidate.

This module is intentionally dependency-light and is the only place that maps
an evidence source to an enforcement disposition.  Callers may add evidence;
they may not promote a heuristic to a hard failure on their own.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from enum import Enum
from typing import Any, Iterable


class EvidenceSource(str, Enum):
    """Provenance classes ordered by what they can actually prove."""

    SYSTEM_SAFETY = "system_safety"
    EXECUTION_FACT = "execution_fact"
    ARTIFACT_DIFF = "artifact_diff"
    EXPLICIT_PUBLIC_TEXT = "explicit_public_text"
    WORKBOOK_SCHEMA = "workbook_schema"
    MODEL_GROUNDED_PROPOSAL = "model_grounded_proposal"
    HEURISTIC_HYPOTHESIS = "heuristic_hypothesis"


class EvidencePhase(str, Enum):
    PRE_EXECUTION = "pre_execution"
    POST_EXECUTION = "post_execution"
    CANDIDATE_SELECTION = "candidate_selection"


class EvidenceDisposition(str, Enum):
    """What the runtime is allowed to do with a failed claim."""

    HARD_BLOCK = "hard_block"
    REPAIR = "repair"
    ADVISORY = "advisory"
    SHADOW = "shadow"


@dataclass(frozen=True)
class EvidenceClaim:
    """A typed, auditable claim used by guards, validators, and selection."""

    code: str
    source: EvidenceSource
    phase: EvidencePhase
    failed: bool
    message: str = ""
    directly_observed: bool = False
    binds_explicit_constraint: bool = False
    safety_impact: bool = False
    disposition: EvidenceDisposition | None = None
    details: dict[str, Any] | None = None

    def authorized(self) -> "EvidenceClaim":
        return replace(self, disposition=decide_disposition(self))

    @property
    def is_hard_failure(self) -> bool:
        claim = self if self.disposition is not None else self.authorized()
        return bool(claim.failed and claim.disposition is EvidenceDisposition.HARD_BLOCK)


def decide_disposition(claim: EvidenceClaim) -> EvidenceDisposition:
    """Return the maximum authority justified by a claim's provenance.

    Safety invariants and directly observed execution/artifact failures may
    block. Literal task requirements may reject a *completed* candidate only
    when an observed artifact proves the mismatch. Model proposals invite a
    bounded repair. Deterministic linguistic guesses remain shadow evidence.
    """

    if not claim.failed:
        return EvidenceDisposition.ADVISORY

    if claim.source is EvidenceSource.SYSTEM_SAFETY:
        return EvidenceDisposition.HARD_BLOCK

    if claim.source in {EvidenceSource.EXECUTION_FACT, EvidenceSource.ARTIFACT_DIFF}:
        if claim.directly_observed or claim.safety_impact:
            return EvidenceDisposition.HARD_BLOCK
        return EvidenceDisposition.REPAIR

    if claim.source is EvidenceSource.EXPLICIT_PUBLIC_TEXT:
        if (
            claim.phase is EvidencePhase.CANDIDATE_SELECTION
            and claim.directly_observed
            and claim.binds_explicit_constraint
        ):
            return EvidenceDisposition.HARD_BLOCK
        return EvidenceDisposition.REPAIR

    if claim.source is EvidenceSource.WORKBOOK_SCHEMA:
        if (
            claim.phase is EvidencePhase.CANDIDATE_SELECTION
            and claim.directly_observed
            and claim.binds_explicit_constraint
        ):
            return EvidenceDisposition.HARD_BLOCK
        return EvidenceDisposition.REPAIR

    if claim.source is EvidenceSource.MODEL_GROUNDED_PROPOSAL:
        return EvidenceDisposition.REPAIR

    return EvidenceDisposition.SHADOW


def authorize_claims(claims: Iterable[EvidenceClaim]) -> tuple[EvidenceClaim, ...]:
    return tuple(claim.authorized() for claim in claims)


def partition_claims(
    claims: Iterable[EvidenceClaim],
) -> dict[EvidenceDisposition, tuple[EvidenceClaim, ...]]:
    authorized = authorize_claims(claims)
    return {
        disposition: tuple(
            claim for claim in authorized if claim.disposition is disposition
        )
        for disposition in EvidenceDisposition
    }


def annotate_issue(issue: dict[str, Any], claim: EvidenceClaim) -> dict[str, Any]:
    """Attach policy metadata without discarding a validator's diagnostics."""

    authorized = claim.authorized()
    annotated = dict(issue)
    annotated["evidence_source"] = authorized.source.value
    annotated["evidence_phase"] = authorized.phase.value
    annotated["runtime_disposition"] = authorized.disposition.value
    annotated["directly_observed"] = authorized.directly_observed
    annotated["binds_explicit_constraint"] = authorized.binds_explicit_constraint
    annotated["safety_impact"] = authorized.safety_impact
    annotated["severity"] = (
        "blocking"
        if authorized.disposition is EvidenceDisposition.HARD_BLOCK
        else "repair"
        if authorized.disposition is EvidenceDisposition.REPAIR
        else "advisory"
        if authorized.disposition is EvidenceDisposition.ADVISORY
        else "shadow"
    )
    return annotated


def hard_failures(claims: Iterable[EvidenceClaim]) -> tuple[EvidenceClaim, ...]:
    return tuple(claim for claim in authorize_claims(claims) if claim.is_hard_failure)

