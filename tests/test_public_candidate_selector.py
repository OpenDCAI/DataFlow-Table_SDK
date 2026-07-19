from __future__ import annotations

from dataclasses import fields, replace
from inspect import signature

import pytest

from processing_sdk_cc.internal.runtime.public_candidate_selector import (
    CandidateOrigin,
    EvidenceClaim,
    EvidenceConfidence,
    EvidenceDimension,
    EvidenceStatus,
    PublicCandidate,
    PublicExecutionEvidence,
    PublicSelectionDecision,
    PublicTaskEvidence,
    SelectionStatus,
    critical_dimensions,
    evaluate_public_candidate,
    pareto_dominates,
    required_dimensions,
    select_public_candidate,
)


def _claim(
    dimension: EvidenceDimension,
    status: EvidenceStatus = EvidenceStatus.PASS,
    *,
    confidence: EvidenceConfidence = EvidenceConfidence.HIGH,
    blocking: bool = False,
    source: str = "validator",
) -> EvidenceClaim:
    return EvidenceClaim(
        dimension=dimension,
        status=status,
        confidence=confidence,
        blocking=blocking,
        source=source,
    )


def _candidate(
    candidate_id: str,
    origin: CandidateOrigin,
    *claims: EvidenceClaim,
    fingerprint: str = "",
    execution: PublicExecutionEvidence | None = None,
    **kwargs: bool,
) -> PublicCandidate:
    return PublicCandidate(
        candidate_id=candidate_id,
        origin=origin,
        execution=execution or PublicExecutionEvidence(execution_ok=True, output_present=True),
        claims=tuple(claims),
        output_fingerprint=fingerprint,
        **kwargs,
    )


def _schema_task() -> PublicTaskEvidence:
    return PublicTaskEvidence(explicit_output_schema=True)


def _schema_candidate(
    candidate_id: str,
    origin: CandidateOrigin,
    *,
    fingerprint: str,
    confidence: EvidenceConfidence = EvidenceConfidence.HIGH,
    **kwargs: bool,
) -> PublicCandidate:
    return _candidate(
        candidate_id,
        origin,
        _claim(EvidenceDimension.SCHEMA, confidence=confidence),
        fingerprint=fingerprint,
        **kwargs,
    )


def test_public_api_types_exclude_benchmark_only_fields() -> None:
    forbidden = {"task_id", "gold", "evaluator", "expected", "score_rule"}
    public_types = (
        PublicTaskEvidence,
        PublicExecutionEvidence,
        EvidenceClaim,
        PublicCandidate,
        PublicSelectionDecision,
    )
    for public_type in public_types:
        names = {item.name.casefold() for item in fields(public_type)}
        assert names.isdisjoint(forbidden)
    assert set(signature(select_public_candidate).parameters).isdisjoint(forbidden)
    assert set(signature(evaluate_public_candidate).parameters).isdisjoint(forbidden)


def test_required_dimensions_come_from_public_operations_and_contracts() -> None:
    task = PublicTaskEvidence(
        modality="xlsx",
        operations=("merge", "group_by", "sort"),
        explicit_output_schema=True,
        explicit_ordering=True,
        workbook_target_range=True,
    )
    assert task.modality == "workbook"
    assert set(required_dimensions(task)) == {
        EvidenceDimension.ARTIFACT,
        EvidenceDimension.PLAN_CONFORMANCE,
        EvidenceDimension.SCHEMA,
        EvidenceDimension.ROWSET,
        EvidenceDimension.CARDINALITY,
        EvidenceDimension.AGGREGATION,
        EvidenceDimension.ORDERING,
        EvidenceDimension.LINEAGE,
        EvidenceDimension.WORKBOOK_PRESERVATION,
    }
    assert {
        EvidenceDimension.CARDINALITY,
        EvidenceDimension.AGGREGATION,
        EvidenceDimension.ORDERING,
        EvidenceDimension.WORKBOOK_PRESERVATION,
    }.issubset(set(critical_dimensions(task)))


def test_unknown_modality_is_rejected() -> None:
    with pytest.raises(ValueError, match="unsupported public modality"):
        PublicTaskEvidence(modality="image")


@pytest.mark.parametrize(
    ("execution_change", "candidate_change", "expected_code"),
    [
        ({"execution_ok": False}, {}, "execution_failed"),
        ({"output_present": False}, {}, "output_missing"),
        ({"output_readable": False}, {}, "output_unreadable"),
        ({"output_within_directory": False}, {}, "output_outside_directory"),
        ({"input_unchanged": False}, {}, "input_mutated"),
        ({"modality_matches": False}, {}, "output_modality_mismatch"),
        ({}, {"plan_conformance_valid": False}, "plan_conformance_failed"),
        ({}, {"semantic_risk_valid": False}, "semantic_risk_blocked"),
        ({}, {"public_checks_valid": False}, "public_check_blocked"),
        ({}, {"public_provenance_only": False}, "non_public_provenance"),
    ],
)
def test_hard_rejects_public_execution_and_validator_failures(
    execution_change: dict[str, bool],
    candidate_change: dict[str, bool],
    expected_code: str,
) -> None:
    execution = replace(
        PublicExecutionEvidence(execution_ok=True, output_present=True),
        **execution_change,
    )
    candidate = _schema_candidate(
        "candidate",
        CandidateOrigin.INCREMENTAL,
        fingerprint="same",
        execution=execution,
        **candidate_change,
    )
    evaluation = evaluate_public_candidate(candidate, _schema_task())
    assert expected_code in evaluation.hard_rejections
    assert not evaluation.selectable


def test_high_confidence_failed_claim_is_a_hard_reject() -> None:
    candidate = _candidate(
        "candidate",
        CandidateOrigin.INCREMENTAL,
        _claim(EvidenceDimension.SCHEMA),
        _claim(EvidenceDimension.VALUE_SEMANTICS, EvidenceStatus.FAIL),
    )
    task = PublicTaskEvidence(explicit_output_schema=True, explicit_value_constraints=True)
    evaluation = evaluate_public_candidate(candidate, task)
    assert any(code.startswith("evidence_failed:value_semantics") for code in evaluation.hard_rejections)
    assert not evaluation.selectable


def test_medium_confidence_failure_is_unresolved_and_cannot_satisfy_a_critical_dimension() -> None:
    candidate = _candidate(
        "candidate",
        CandidateOrigin.INCREMENTAL,
        _claim(EvidenceDimension.SCHEMA),
        _claim(
            EvidenceDimension.VALUE_SEMANTICS,
            EvidenceStatus.FAIL,
            confidence=EvidenceConfidence.MEDIUM,
        ),
    )
    task = PublicTaskEvidence(explicit_output_schema=True, explicit_value_constraints=True)
    evaluation = evaluate_public_candidate(candidate, task, minimum_coverage=0.0)
    assert evaluation.eligible
    assert EvidenceDimension.VALUE_SEMANTICS in evaluation.unresolved_dimensions
    assert not evaluation.selectable


def test_not_applicable_claim_does_not_increase_coverage() -> None:
    candidate = _candidate(
        "candidate",
        CandidateOrigin.INCREMENTAL,
        _claim(EvidenceDimension.SCHEMA, EvidenceStatus.NOT_APPLICABLE),
    )
    evaluation = evaluate_public_candidate(candidate, _schema_task(), minimum_coverage=0.0)
    assert evaluation.coverage == pytest.approx(2 / 3)
    assert EvidenceDimension.SCHEMA in evaluation.unresolved_dimensions


def test_duplicate_passes_do_not_inflate_coverage_or_support() -> None:
    one = _candidate(
        "one",
        CandidateOrigin.INCREMENTAL,
        _claim(EvidenceDimension.SCHEMA, source="validator_a"),
    )
    duplicate = _candidate(
        "duplicate",
        CandidateOrigin.MONOLITHIC,
        _claim(EvidenceDimension.SCHEMA, source="validator_a"),
        _claim(EvidenceDimension.SCHEMA, source="validator_b"),
    )
    one_eval = evaluate_public_candidate(one, _schema_task())
    duplicate_eval = evaluate_public_candidate(duplicate, _schema_task())
    assert duplicate_eval.coverage == one_eval.coverage == 1.0
    assert duplicate_eval.support_score == one_eval.support_score == 1.0


def test_execution_success_alone_is_not_semantic_support() -> None:
    candidate = _candidate("candidate", CandidateOrigin.INCREMENTAL)
    evaluation = evaluate_public_candidate(candidate, _schema_task())
    assert evaluation.eligible
    assert not evaluation.selectable
    assert EvidenceDimension.SCHEMA in evaluation.unresolved_dimensions


def test_candidate_below_coverage_threshold_is_not_selectable() -> None:
    task = PublicTaskEvidence(operations=("derive",))
    candidate = _candidate(
        "candidate",
        CandidateOrigin.INCREMENTAL,
        _claim(EvidenceDimension.VALUE_SEMANTICS),
    )
    evaluation = evaluate_public_candidate(candidate, task)
    assert evaluation.coverage == pytest.approx(0.6)
    assert not evaluation.selectable


def test_unresolved_critical_dimension_blocks_selection_even_with_relaxed_coverage() -> None:
    task = PublicTaskEvidence(explicit_value_constraints=True)
    candidate = _candidate(
        "candidate",
        CandidateOrigin.INCREMENTAL,
        _claim(EvidenceDimension.SCHEMA),
    )
    evaluation = evaluate_public_candidate(candidate, task, minimum_coverage=0.1)
    assert evaluation.coverage >= 0.1
    assert not evaluation.selectable


def test_only_publicly_supported_candidate_is_selected() -> None:
    good = _schema_candidate(
        "good",
        CandidateOrigin.MONOLITHIC,
        fingerprint="good-output",
    )
    bad = _schema_candidate(
        "bad",
        CandidateOrigin.INCREMENTAL,
        fingerprint="bad-output",
        semantic_risk_valid=False,
    )
    decision = select_public_candidate((bad, good), _schema_task())
    assert decision.status is SelectionStatus.SELECTED
    assert decision.selected_candidate_id == "good"


def test_identical_output_prefers_incremental_candidate() -> None:
    monolithic = _schema_candidate(
        "monolithic",
        CandidateOrigin.MONOLITHIC,
        fingerprint="logical-table-hash",
    )
    incremental = _schema_candidate(
        "incremental",
        CandidateOrigin.INCREMENTAL,
        fingerprint="logical-table-hash",
    )
    decision = select_public_candidate((monolithic, incremental), _schema_task())
    assert decision.status is SelectionStatus.SELECTED
    assert decision.selected_candidate_id == "incremental"
    assert decision.identical_output


def test_empty_fingerprints_are_not_treated_as_identical_outputs() -> None:
    left = _schema_candidate("left", CandidateOrigin.INCREMENTAL, fingerprint="")
    right = _schema_candidate("right", CandidateOrigin.MONOLITHIC, fingerprint="")
    decision = select_public_candidate((left, right), _schema_task())
    assert decision.status is SelectionStatus.ABSTAIN
    assert not decision.identical_output


def test_pareto_dominance_selects_stronger_public_evidence() -> None:
    strong = _schema_candidate(
        "strong",
        CandidateOrigin.INCREMENTAL,
        fingerprint="strong-output",
        confidence=EvidenceConfidence.HIGH,
    )
    weak = _schema_candidate(
        "weak",
        CandidateOrigin.MONOLITHIC,
        fingerprint="weak-output",
        confidence=EvidenceConfidence.MEDIUM,
    )
    strong_eval = evaluate_public_candidate(strong, _schema_task())
    weak_eval = evaluate_public_candidate(weak, _schema_task())
    assert pareto_dominates(strong_eval, weak_eval)
    assert not pareto_dominates(weak_eval, strong_eval)
    decision = select_public_candidate((weak, strong), _schema_task())
    assert decision.selected_candidate_id == "strong"
    assert decision.reason == "public_evidence_pareto_dominance"


def test_non_identical_outputs_with_cross_dimension_tradeoff_abstain() -> None:
    task = PublicTaskEvidence(operations=("derive",))
    left = _candidate(
        "left",
        CandidateOrigin.INCREMENTAL,
        _claim(EvidenceDimension.SCHEMA, confidence=EvidenceConfidence.HIGH),
        _claim(EvidenceDimension.VALUE_SEMANTICS, confidence=EvidenceConfidence.HIGH),
        _claim(EvidenceDimension.LINEAGE, confidence=EvidenceConfidence.LOW),
        fingerprint="left-output",
    )
    right = _candidate(
        "right",
        CandidateOrigin.MONOLITHIC,
        _claim(EvidenceDimension.SCHEMA, confidence=EvidenceConfidence.MEDIUM),
        _claim(EvidenceDimension.VALUE_SEMANTICS, confidence=EvidenceConfidence.HIGH),
        _claim(EvidenceDimension.LINEAGE, confidence=EvidenceConfidence.HIGH),
        fingerprint="right-output",
    )
    decision = select_public_candidate((left, right), task)
    assert decision.status is SelectionStatus.ABSTAIN
    assert decision.selected_candidate_id is None
    assert decision.reason == "non_identical_outputs_without_public_evidence_dominance"


def test_equal_evidence_with_different_outputs_abstains() -> None:
    incremental = _schema_candidate(
        "incremental",
        CandidateOrigin.INCREMENTAL,
        fingerprint="output-a",
    )
    monolithic = _schema_candidate(
        "monolithic",
        CandidateOrigin.MONOLITHIC,
        fingerprint="output-b",
    )
    decision = select_public_candidate((incremental, monolithic), _schema_task())
    assert decision.status is SelectionStatus.ABSTAIN
    assert decision.selected_candidate_id is None


def test_selection_is_invariant_to_candidate_order() -> None:
    strong = _schema_candidate(
        "strong",
        CandidateOrigin.INCREMENTAL,
        fingerprint="output-a",
    )
    weak = _schema_candidate(
        "weak",
        CandidateOrigin.MONOLITHIC,
        fingerprint="output-b",
        confidence=EvidenceConfidence.MEDIUM,
    )
    forward = select_public_candidate((strong, weak), _schema_task())
    reverse = select_public_candidate((weak, strong), _schema_task())
    assert forward.status == reverse.status == SelectionStatus.SELECTED
    assert forward.selected_candidate_id == reverse.selected_candidate_id == "strong"


def test_no_candidates_abstains() -> None:
    decision = select_public_candidate((), _schema_task())
    assert decision.status is SelectionStatus.ABSTAIN
    assert decision.selected_candidate_id is None


def test_duplicate_candidate_ids_are_rejected() -> None:
    first = _schema_candidate("same", CandidateOrigin.INCREMENTAL, fingerprint="a")
    second = _schema_candidate("same", CandidateOrigin.MONOLITHIC, fingerprint="b")
    with pytest.raises(ValueError, match="must be unique"):
        select_public_candidate((first, second), _schema_task())


def test_more_than_two_candidates_are_rejected() -> None:
    candidates = tuple(
        _schema_candidate(str(index), CandidateOrigin.INCREMENTAL, fingerprint=str(index))
        for index in range(3)
    )
    with pytest.raises(ValueError, match="at most two"):
        select_public_candidate(candidates, _schema_task())


def test_invalid_coverage_threshold_is_rejected() -> None:
    candidate = _schema_candidate("candidate", CandidateOrigin.INCREMENTAL, fingerprint="a")
    with pytest.raises(ValueError, match="between 0 and 1"):
        evaluate_public_candidate(candidate, _schema_task(), minimum_coverage=1.1)


def test_blocking_claim_must_be_a_failure() -> None:
    with pytest.raises(ValueError, match="failed evidence claim"):
        _claim(EvidenceDimension.SCHEMA, EvidenceStatus.PASS, blocking=True)


def test_operation_aliases_normalize_required_dimensions() -> None:
    task = PublicTaskEvidence(
        operations=("group_by", "reorder_columns", "concat_rows"),
        explicit_cardinality_contract=True,
    )
    assert required_dimensions(task) == (
        EvidenceDimension.ARTIFACT,
        EvidenceDimension.PLAN_CONFORMANCE,
        EvidenceDimension.SCHEMA,
        EvidenceDimension.ROWSET,
        EvidenceDimension.CARDINALITY,
        EvidenceDimension.AGGREGATION,
        EvidenceDimension.LINEAGE,
    )


def test_critical_dimensions_are_ordered_and_subset_of_required() -> None:
    task = PublicTaskEvidence(
        operations=("merge", "sort"),
        explicit_output_schema=True,
        explicit_cardinality_contract=True,
        explicit_ordering=True,
        explicit_value_constraints=True,
    )
    required = required_dimensions(task)
    critical = critical_dimensions(task)
    assert set(critical).issubset(set(required))
    assert critical == (
        EvidenceDimension.ARTIFACT,
        EvidenceDimension.PLAN_CONFORMANCE,
        EvidenceDimension.SCHEMA,
        EvidenceDimension.ROWSET,
        EvidenceDimension.CARDINALITY,
        EvidenceDimension.VALUE_SEMANTICS,
        EvidenceDimension.ORDERING,
        EvidenceDimension.LINEAGE,
    )


def test_candidate_id_is_trimmed_and_empty_is_rejected() -> None:
    candidate = _schema_candidate(
        "  candidate-id  ",
        CandidateOrigin.INCREMENTAL,
        fingerprint="fp",
    )
    assert candidate.candidate_id == "candidate-id"

    with pytest.raises(ValueError, match="candidate_id must be non-empty"):
        _schema_candidate("   ", CandidateOrigin.INCREMENTAL, fingerprint="fp")


def test_unresolved_dimensions_follow_required_dimension_order() -> None:
    task = PublicTaskEvidence(
        operations=("merge",),
        explicit_cardinality_contract=True,
    )
    candidate = _candidate(
        "candidate",
        CandidateOrigin.INCREMENTAL,
        _claim(EvidenceDimension.SCHEMA),
    )
    evaluation = evaluate_public_candidate(candidate, task, minimum_coverage=0.0)
    assert evaluation.coverage == pytest.approx(3 / 6)
    assert evaluation.unresolved_dimensions == (
        EvidenceDimension.ROWSET,
        EvidenceDimension.CARDINALITY,
        EvidenceDimension.LINEAGE,
    )


def test_blocking_low_confidence_fail_is_still_a_hard_reject() -> None:
    task = PublicTaskEvidence(operations=("derive",), explicit_value_constraints=True)
    candidate = _candidate(
        "candidate",
        CandidateOrigin.INCREMENTAL,
        _claim(EvidenceDimension.SCHEMA),
        _claim(
            EvidenceDimension.VALUE_SEMANTICS,
            EvidenceStatus.FAIL,
            confidence=EvidenceConfidence.LOW,
            blocking=True,
        ),
    )
    evaluation = evaluate_public_candidate(candidate, task)
    assert not evaluation.eligible
    assert not evaluation.selectable
    assert any(code.startswith("evidence_failed:value_semantics") for code in evaluation.hard_rejections)


def test_pareto_dominance_with_confidence_preferences() -> None:
    task = PublicTaskEvidence(operations=("sort",), explicit_output_schema=True)
    left = _candidate(
        "left",
        CandidateOrigin.INCREMENTAL,
        _claim(EvidenceDimension.SCHEMA),
        _claim(EvidenceDimension.ROWSET),
        _claim(EvidenceDimension.ORDERING, confidence=EvidenceConfidence.MEDIUM),
        fingerprint="left",
    )
    right = _candidate(
        "right",
        CandidateOrigin.MONOLITHIC,
        _claim(EvidenceDimension.SCHEMA),
        _claim(EvidenceDimension.ROWSET),
        _claim(EvidenceDimension.ORDERING, confidence=EvidenceConfidence.HIGH),
        fingerprint="right",
    )
    decision = select_public_candidate((left, right), task)
    assert decision.status is SelectionStatus.SELECTED
    assert decision.selected_candidate_id == "right"
    assert decision.reason == "public_evidence_pareto_dominance"


def test_serializeable_selection_api_has_no_leak_fields() -> None:
    forbidden = {"task_id", "gold", "evaluator", "expected"}
    serializable = (
        fields(PublicExecutionEvidence),
        fields(EvidenceClaim),
        fields(PublicCandidate),
        fields(PublicTaskEvidence),
        fields(PublicSelectionDecision),
    )
    assert all(
        item.name.casefold() not in forbidden
        for itemset in serializable
        for item in itemset
    )
