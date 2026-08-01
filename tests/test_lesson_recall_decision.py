from __future__ import annotations

from processing_sdk_cc.internal.runtime.lesson_recall import (
    build_lesson_recall_decision,
    lesson_recall_manifest,
    observed_problem_from_failure_families,
    operation_families_from_failure_families,
    operation_family_from_failure_families,
    selected_lesson_items_for_decision,
)


def _join_lesson(**overrides):
    item = {
        "lesson_id": "csv_normalized_key_join_cardinality",
        "title": "CSV normalized join key and cardinality discipline",
        "eligible": True,
        "score": 0.6,
        "families": ["join", "entity_matching"],
        "matched_terms": ["merge", "candidate join keys"],
        "missing_evidence": [],
        "denied_by_terms": [],
        "allowed_mutation_scope": ["join_key_binding", "join_cardinality"],
        "hygiene_rule_codes": ["public_composite_entity_match_full_key"],
    }
    item.update(overrides)
    return item


def _string_mapping_lesson(**overrides):
    item = {
        "lesson_id": "csv_literal_vs_contains_transform_scope",
        "title": "CSV literal mapping versus contains-rule scope",
        "eligible": True,
        "score": 0.55,
        "families": ["string_formatting", "category_mapping"],
        "matched_terms": ["standardize", "contains", "mapping"],
        "missing_evidence": [],
        "denied_by_terms": [],
        "allowed_mutation_scope": ["literal_mapping_condition", "string_format_block"],
        "hygiene_rule_codes": [],
    }
    item.update(overrides)
    return item


def _left_retention_lesson(**overrides):
    item = {
        "lesson_id": "csv_left_retention_join_policy",
        "title": "CSV left-retention join policy",
        "eligible": True,
        "score": 0.17,
        "families": ["join", "rowset_semantics"],
        "matched_terms": ["preserve", ".merge("],
        "missing_evidence": [],
        "denied_by_terms": [],
        "allowed_mutation_scope": ["join_key_binding", "join_cardinality"],
        "hygiene_rule_codes": ["inner_merge_loses_left_rows_under_left_retention_language"],
        "metadata": {"initial_prompt_priority": "critical"},
    }
    item.update(overrides)
    return item


def test_lesson_recall_manifest_exposes_self_analysis_template() -> None:
    manifest = lesson_recall_manifest()

    assert manifest["schema_version"] == "dataflow.sdk_lesson_recall_manifest.v1"
    assert manifest["self_analysis_template"]["schema_version"] == "dataflow.sdk_lesson_self_analysis_template.v1"
    assert "join" in manifest["family_aliases"]


def test_initial_lesson_recall_observes_metadata_only() -> None:
    decision = build_lesson_recall_decision(
        operation_family="join",
        observed_problem="no_observed_problem",
        modality="csv",
        public_evidence={"left table", "right table", "candidate join keys"},
        lesson_items=[_join_lesson()],
        allowed_scope=["join_key_binding"],
        protected_invariants=["row grain/cardinality"],
        runtime_phase="initial",
    )

    assert decision["decision"] == "observe_metadata_only"
    assert decision["apply_now_ids"] == []
    assert decision["observe_only_ids"] == ["csv_normalized_key_join_cardinality"]
    assert decision["minimal_applicable_lesson_ids"] == []


def test_repair_lesson_recall_applies_minimal_evidence_backed_lesson() -> None:
    decision = build_lesson_recall_decision(
        operation_family="join",
        observed_problem="execution_error",
        modality="csv",
        public_evidence={"left table", "right table", "candidate join keys"},
        lesson_items=[
            _join_lesson(),
            _join_lesson(lesson_id="csv_join_extra_variant", score=0.2),
        ],
        allowed_scope=["join_key_binding"],
        protected_invariants=["row grain/cardinality"],
        runtime_phase="repair",
        max_apply_now=1,
    )

    assert decision["decision"] == "apply_minimal_lessons"
    assert decision["apply_now_ids"] == ["csv_normalized_key_join_cardinality"]
    assert decision["minimal_applicable_lesson_ids"] == ["csv_normalized_key_join_cardinality"]


def test_repair_lesson_recall_prioritizes_failure_fit_over_initial_priority() -> None:
    decision = build_lesson_recall_decision(
        operation_family="join",
        observed_problem="execution_error",
        modality="csv",
        public_evidence={"left table", "right table", "candidate join keys"},
        lesson_items=[
            _left_retention_lesson(score=0.17),
            _join_lesson(score=0.44),
        ],
        allowed_scope=["join_key_binding", "join_cardinality"],
        protected_invariants=["row grain/cardinality"],
        runtime_phase="repair",
        max_apply_now=1,
    )

    assert decision["apply_now_ids"] == ["csv_normalized_key_join_cardinality"]
    assert decision["suppressed_by_family_budget_ids"] == ["csv_left_retention_join_policy"]


def test_repair_lesson_recall_applies_one_lesson_per_operation_family() -> None:
    decision = build_lesson_recall_decision(
        operation_family="join",
        operation_families=["join", "string_formatting", "schema_projection"],
        observed_problem="semantic_ambiguity",
        modality="csv",
        public_evidence={"left table", "right table", "candidate join keys", "public transform rules"},
        lesson_items=[
            _join_lesson(),
            _join_lesson(lesson_id="csv_join_second_variant", score=0.51),
            _string_mapping_lesson(),
        ],
        allowed_scope=["join_key_binding", "literal_mapping_condition"],
        protected_invariants=["row grain/cardinality", "schema/order"],
        runtime_phase="repair",
    )

    assert decision["decision"] == "apply_minimal_lessons"
    assert decision["operation_family"] == "join"
    assert decision["operation_families"][:2] == ["join", "string_formatting"]
    assert decision["apply_now_ids"] == [
        "csv_normalized_key_join_cardinality",
        "csv_literal_vs_contains_transform_scope",
    ]
    assert "csv_join_second_variant" not in decision["apply_now_ids"]
    by_id = {item["lesson_id"]: item for item in decision["apply_now"]}
    assert by_id["csv_normalized_key_join_cardinality"]["matched_operation_family"] == "join"
    assert by_id["csv_literal_vs_contains_transform_scope"]["matched_operation_family"] == "string_formatting"


def test_string_mapping_lesson_requires_public_transform_evidence() -> None:
    decision = build_lesson_recall_decision(
        operation_family="string_formatting",
        observed_problem="semantic_ambiguity",
        modality="csv",
        public_evidence={"output schema"},
        lesson_items=[_string_mapping_lesson(eligible=False, missing_evidence=["public transform rules"])],
        allowed_scope=["literal_mapping_condition", "string_format_block"],
        protected_invariants=["schema/order"],
        runtime_phase="repair",
    )

    assert decision["apply_now_ids"] == []
    by_id = {item["lesson_id"]: item for item in decision["blocked"]}
    assert "missing_required_public_evidence" in by_id["csv_literal_vs_contains_transform_scope"]["blocked_reasons"]


def test_lesson_recall_blocks_missing_or_mismatched_lessons() -> None:
    projection = _join_lesson(
        lesson_id="csv_final_projection_output_contract",
        families=["schema_projection"],
        allowed_mutation_scope=["final_projection"],
    )
    missing = _join_lesson(
        lesson_id="csv_missing_key_evidence",
        eligible=False,
        missing_evidence=["right table"],
    )
    decision = build_lesson_recall_decision(
        operation_family="join",
        observed_problem="execution_error",
        modality="csv",
        public_evidence={"left table"},
        lesson_items=[projection, missing],
        allowed_scope=["join_key_binding"],
        runtime_phase="repair",
    )

    assert decision["apply_now_ids"] == []
    by_id = {item["lesson_id"]: item for item in decision["blocked"]}
    assert "operation_family_mismatch" in by_id["csv_final_projection_output_contract"]["blocked_reasons"]
    assert "missing_required_public_evidence" in by_id["csv_missing_key_evidence"]["blocked_reasons"]
    assert decision["decision"] == "inspect_more_or_block_repair"


def test_selected_lesson_items_for_decision_returns_apply_now_only() -> None:
    apply_item = _join_lesson()
    blocked_item = _join_lesson(lesson_id="blocked", eligible=False, missing_evidence=["right table"])
    decision = build_lesson_recall_decision(
        operation_family="join",
        observed_problem="execution_error",
        modality="csv",
        public_evidence={"left table", "right table", "candidate join keys"},
        lesson_items=[apply_item, blocked_item],
        allowed_scope=["join_key_binding"],
        runtime_phase="repair",
    )

    selected = selected_lesson_items_for_decision([apply_item, blocked_item], decision)
    assert [item["lesson_id"] for item in selected] == ["csv_normalized_key_join_cardinality"]


def test_failure_family_helpers_feed_self_analysis() -> None:
    families = ["pivot", "schema_projection"]

    assert operation_family_from_failure_families(families) == "pivot"
    assert operation_families_from_failure_families(["join", "string", "schema_projection"]) == [
        "join",
        "string_formatting",
        "schema_projection",
    ]
    assert observed_problem_from_failure_families(families) == "wrong_grain"
