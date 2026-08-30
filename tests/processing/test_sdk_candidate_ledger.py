from __future__ import annotations

import unittest

from tableflow.processing.runtime.candidate_ledger import select_candidate_ledger
from tableflow.processing.runtime.evidence_policy import EvidenceSource
from tableflow.processing.runtime.public_candidate_selector import (
    CandidateOrigin,
    EvidenceClaim,
    EvidenceDimension,
    EvidenceStatus,
    PublicCandidate,
    PublicExecutionEvidence,
    PublicTaskEvidence,
)


def _candidate(candidate_id: str, claims: list[EvidenceClaim]) -> PublicCandidate:
    return PublicCandidate(
        candidate_id=candidate_id,
        origin=CandidateOrigin.MONOLITHIC,
        execution=PublicExecutionEvidence(execution_ok=True, output_present=True),
        claims=tuple(claims),
    )


def _observed(
    dimension: EvidenceDimension,
    status: EvidenceStatus,
) -> EvidenceClaim:
    return EvidenceClaim(
        dimension,
        status,
        evidence_source=EvidenceSource.ARTIFACT_DIFF,
        directly_observed=True,
    )


class SDKCandidateLedgerTests(unittest.TestCase):
    def test_later_repair_cannot_regress_a_satisfied_dimension(self) -> None:
        first = _candidate(
            "attempt_1",
            [_observed(EvidenceDimension.SCHEMA, EvidenceStatus.PASS)],
        )
        second = _candidate(
            "attempt_2",
            [
                EvidenceClaim(
                    EvidenceDimension.SCHEMA,
                    EvidenceStatus.FAIL,
                    evidence_source=EvidenceSource.MODEL_GROUNDED_PROPOSAL,
                ),
                _observed(EvidenceDimension.ROWSET, EvidenceStatus.PASS),
            ],
        )
        decision = select_candidate_ledger(
            [first, second],
            PublicTaskEvidence(explicit_rowset_contract=True),
        )
        self.assertEqual(decision.selected_candidate_id, "attempt_1")
        self.assertIn("would_regress_satisfied_evidence", decision.events[-1].reason)

    def test_later_candidate_replaces_only_with_no_worse_concrete_gain(self) -> None:
        first = _candidate(
            "attempt_1",
            [_observed(EvidenceDimension.SCHEMA, EvidenceStatus.PASS)],
        )
        second = _candidate(
            "attempt_2",
            [
                _observed(EvidenceDimension.SCHEMA, EvidenceStatus.PASS),
                _observed(EvidenceDimension.ROWSET, EvidenceStatus.PASS),
            ],
        )
        decision = select_candidate_ledger(
            [first, second],
            PublicTaskEvidence(explicit_rowset_contract=True),
        )
        self.assertEqual(decision.selected_candidate_id, "attempt_2")

    def test_ledger_accepts_more_than_two_attempts_and_keeps_best_evidence(self) -> None:
        candidates = [
            _candidate(
                f"attempt_{index}",
                [_observed(EvidenceDimension.SCHEMA, EvidenceStatus.PASS)],
            )
            for index in range(1, 5)
        ]
        decision = select_candidate_ledger(candidates, PublicTaskEvidence())
        self.assertEqual(len(decision.evaluations), 4)
        self.assertEqual(decision.selected_candidate_id, "attempt_1")

    def test_only_authorized_observed_failure_hard_rejects(self) -> None:
        heuristic_failure = _candidate(
            "heuristic",
            [
                EvidenceClaim(
                    EvidenceDimension.SCHEMA,
                    EvidenceStatus.FAIL,
                    confidence="high",
                    blocking=True,
                    evidence_source=EvidenceSource.HEURISTIC_HYPOTHESIS,
                )
            ],
        )
        observed_failure = _candidate(
            "observed",
            [
                EvidenceClaim(
                    EvidenceDimension.SCHEMA,
                    EvidenceStatus.FAIL,
                    evidence_source=EvidenceSource.ARTIFACT_DIFF,
                    directly_observed=True,
                )
            ],
        )
        decision = select_candidate_ledger(
            [heuristic_failure, observed_failure],
            PublicTaskEvidence(),
        )
        self.assertEqual(decision.selected_candidate_id, "heuristic")
        self.assertFalse(decision.evaluations[0].hard_rejections)
        self.assertTrue(decision.evaluations[1].hard_rejections)

    def test_heuristic_failure_cannot_prevent_an_observed_improvement(self) -> None:
        first = _candidate(
            "attempt_1",
            [_observed(EvidenceDimension.SCHEMA, EvidenceStatus.PASS)],
        )
        second = _candidate(
            "attempt_2",
            [
                EvidenceClaim(
                    EvidenceDimension.SCHEMA,
                    EvidenceStatus.FAIL,
                    evidence_source=EvidenceSource.HEURISTIC_HYPOTHESIS,
                ),
                _observed(EvidenceDimension.SCHEMA, EvidenceStatus.PASS),
                _observed(EvidenceDimension.ROWSET, EvidenceStatus.PASS),
            ],
        )
        decision = select_candidate_ledger(
            [first, second],
            PublicTaskEvidence(explicit_rowset_contract=True),
        )
        self.assertEqual(decision.selected_candidate_id, "attempt_2")

    def test_model_self_report_cannot_certify_a_candidate_dimension(self) -> None:
        candidate = _candidate(
            "attempt_1",
            [
                EvidenceClaim(
                    EvidenceDimension.SCHEMA,
                    EvidenceStatus.PASS,
                    evidence_source=EvidenceSource.MODEL_GROUNDED_PROPOSAL,
                )
            ],
        )
        decision = select_candidate_ledger([candidate], PublicTaskEvidence())
        schema = next(
            item
            for item in decision.evaluations[0].dimensions
            if item.dimension is EvidenceDimension.SCHEMA
        )
        self.assertEqual(schema.status, EvidenceStatus.UNKNOWN.value)


if __name__ == "__main__":
    unittest.main()
