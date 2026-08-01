from __future__ import annotations

from typing import Any

from processing_sdk_cc.internal.runtime.tabular_ir import build_tabular_ir
from processing_sdk_cc.internal.runtime.tabular_optimizer import build_tabular_optimizer_plan


def _manifest(count: int) -> list[dict[str, Any]]:
    return [
        {"input_index": index, "local_name": f"input{index}.csv", "suffix": ".csv"}
        for index in range(1, count + 1)
    ]


def _relationship(
    left_input: str,
    right_input: str,
    left_column: str,
    right_column: str,
    *,
    left_rows: int = 100,
    right_rows: int = 100,
    left_distinct: int = 100,
    right_distinct: int = 100,
    left_coverage: float = 1.0,
    right_coverage: float = 1.0,
    estimated_rows: int = 100,
    many_to_many: bool = False,
) -> dict[str, Any]:
    return {
        "left_input": left_input,
        "right_input": right_input,
        "left_column": left_column,
        "right_column": right_column,
        "name_similarity": 1.0,
        "left_overlap_coverage": left_coverage,
        "right_overlap_coverage": right_coverage,
        "left_rows": left_rows,
        "right_rows": right_rows,
        "left_distinct": left_distinct,
        "right_distinct": right_distinct,
        "left_key_likelihood": 0.95,
        "right_key_likelihood": 0.95,
        "left_unique": left_distinct == left_rows,
        "right_unique": right_distinct == right_rows,
        "estimated_inner_rows": estimated_rows,
        "estimated_materialized_bytes_lower_bound": estimated_rows * 128,
        "many_to_many": many_to_many,
    }


def test_ir_and_optimizer_keep_three_part_public_key_atomic() -> None:
    task = (
        "Rule 1: Inner join input1 and input2 based on entity_id, event_date, and sequence_no fields, "
        "retaining successfully matched records."
    )
    keys = ["entity_id", "event_date", "sequence_no"]
    profile = {
        "inputs": [
            {
                "input_name": name,
                "path": f"{name}.csv",
                "shape": [100, 4],
                "columns": keys + [f"payload_{name}"],
                "compound_key_profiles": [
                    {
                        "columns": keys,
                        "distinct_count": 100,
                        "uniqueness_ratio": 1.0,
                        "null_row_count": 0,
                    }
                ],
            }
            for name in ("input1", "input2")
        ],
        "cross_table_relationships": [
            _relationship("input1", "input2", "entity_id", "entity_id", left_distinct=4, right_distinct=4, estimated_rows=2500, many_to_many=True),
            _relationship("input1", "input2", "event_date", "event_date", left_distinct=20, right_distinct=20, estimated_rows=500, many_to_many=True),
            _relationship("input1", "input2", "sequence_no", "sequence_no", left_distinct=25, right_distinct=25, estimated_rows=100, many_to_many=True),
        ],
    }

    ir = build_tabular_ir(
        task_objective=task,
        workspace_manifest=_manifest(2),
        data_profiling=profile,
    )
    binding = ir["nodes"][0]["parameters"]["join"]
    assert binding["key_mode"] == "composite_same_name"
    assert binding["public_left_keys"] == keys
    assert binding["public_right_keys"] == keys

    optimizer = build_tabular_optimizer_plan(
        task_objective=task,
        data_profiling=profile,
        tabular_ir=ir,
    )
    logical = optimizer["logical_plan"][0]
    selected = logical["selected_public_binding"]
    physical = logical["physical_plan"]
    assert selected["candidate_kind"] == "explicit_composite_public_key"
    assert selected["left_columns"] == keys
    assert selected["right_columns"] == keys
    assert physical["left_keys"] == keys
    assert physical["right_keys"] == keys
    assert physical["validate"] == "one_to_one"
    assert physical["join_constraints"]["prohibit_partial_composite_key"] is True
    assert {
        reason
        for candidate in logical["rejected_join_candidates"]
        for reason in candidate["rejection_reasons"]
    } == {"rejected_partial_or_conflicting_public_join_keys"}


def test_generic_key_language_does_not_invent_literal_key_column() -> None:
    task = (
        "Rule 1: Identify common key columns in input1 and input2, merge the two tables based on those columns, "
        "and retain all matched records."
    )
    profile = {
        "inputs": [
            {"input_name": "input1", "path": "input1.csv", "shape": [100, 3], "columns": ["record_id", "segment", "value"]},
            {"input_name": "input2", "path": "input2.csv", "shape": [100, 3], "columns": ["record_id", "segment", "label"]},
        ],
        "cross_table_relationships": [
            _relationship("input1", "input2", "segment", "segment", left_distinct=4, right_distinct=4, estimated_rows=2500, many_to_many=True),
            _relationship("input1", "input2", "record_id", "record_id"),
        ],
    }
    ir = build_tabular_ir(task_objective=task, workspace_manifest=_manifest(2), data_profiling=profile)
    binding = ir["nodes"][0]["parameters"]["join"]
    assert binding["public_key_pair"] == []
    assert binding["key_mode"] == "unresolved"
    assert binding["semantic_key_discovery_required"] is True

    optimizer = build_tabular_optimizer_plan(task_objective=task, data_profiling=profile, tabular_ir=ir)
    selected = optimizer["logical_plan"][0]["selected_public_binding"]
    assert (selected["left_column"], selected["right_column"]) == ("record_id", "record_id")


def test_left_join_risk_uses_retained_side_as_expansion_reference() -> None:
    task = "Rule 1: Left join input1 and input2 on ref_id column, keeping all rows from input1."
    profile = {
        "inputs": [
            {"input_name": "input1", "path": "input1.csv", "shape": [100, 2], "columns": ["ref_id", "value"]},
            {"input_name": "input2", "path": "input2.csv", "shape": [10000, 2], "columns": ["ref_id", "label"]},
        ],
        "cross_table_relationships": [
            _relationship(
                "input1",
                "input2",
                "ref_id",
                "ref_id",
                left_rows=100,
                right_rows=10000,
                left_distinct=50,
                right_distinct=1000,
                estimated_rows=500,
                many_to_many=True,
            )
        ],
    }
    ir = build_tabular_ir(task_objective=task, workspace_manifest=_manifest(2), data_profiling=profile)
    optimizer = build_tabular_optimizer_plan(task_objective=task, data_profiling=profile, tabular_ir=ir)
    physical = optimizer["logical_plan"][0]["physical_plan"]
    assert physical["risk"]["level"] == "high"
    assert physical["risk"]["expansion_factor"] == 5.0
    assert physical["risk"]["expansion_reference"] == "retained_left_rows"
    assert "projected" in physical["implementation"]
    assert "budget_guard" in physical["implementation"]


def test_left_join_candidate_score_uses_left_coverage_and_right_uniqueness() -> None:
    task = (
        "Rule 1: Identify common key columns in input1 and input2, merge them while keeping all rows from input1."
    )
    profile = {
        "inputs": [
            {"input_name": "input1", "path": "input1.csv", "shape": [100, 3], "columns": ["stable_ref", "sparse_ref", "value"]},
            {"input_name": "input2", "path": "input2.csv", "shape": [100, 3], "columns": ["stable_ref", "sparse_ref", "label"]},
        ],
        "cross_table_relationships": [
            _relationship("input1", "input2", "sparse_ref", "sparse_ref", left_coverage=0.1, right_coverage=1.0),
            _relationship("input1", "input2", "stable_ref", "stable_ref", left_coverage=0.9, right_coverage=0.2),
        ],
    }
    ir = build_tabular_ir(task_objective=task, workspace_manifest=_manifest(2), data_profiling=profile)
    optimizer = build_tabular_optimizer_plan(task_objective=task, data_profiling=profile, tabular_ir=ir)
    selected = optimizer["logical_plan"][0]["selected_public_binding"]
    assert selected["left_column"] == "stable_ref"
    assert "right_side_unique_for_left_join" in selected["selection_reasons"]


def test_optimizer_reorders_only_profile_connected_multiway_inner_join() -> None:
    task = "Rule 1: Inner join input1, input2, and input3 on entity_id field, retaining successfully matched records."
    profile = {
        "inputs": [
            {"input_name": f"input{index}", "path": f"input{index}.csv", "shape": [100, 2], "columns": ["entity_id", f"v{index}"]}
            for index in range(1, 4)
        ],
        "cross_table_relationships": [
            _relationship("input1", "input2", "entity_id", "entity_id", estimated_rows=80),
            _relationship("input1", "input3", "entity_id", "entity_id", estimated_rows=500, left_distinct=20, right_distinct=20, many_to_many=True),
            _relationship("input2", "input3", "entity_id", "entity_id", estimated_rows=120),
        ],
    }
    ir = build_tabular_ir(task_objective=task, workspace_manifest=_manifest(3), data_profiling=profile)
    optimizer = build_tabular_optimizer_plan(task_objective=task, data_profiling=profile, tabular_ir=ir)
    order = optimizer["join_order_plan"][0]
    assert order["reorder_scope"] == "associative_inner_raw_inputs_only"
    assert order["order_locked"] is False
    assert [
        {step["left_input"], step["right_input"]}
        for step in order["recommended_pair_sequence"]
    ] == [{"input1", "input2"}, {"input2", "input3"}]


def test_optimizer_does_not_reorder_multiway_join_through_high_risk_edge() -> None:
    task = "Rule 1: Inner join input1, input2, and input3 on entity_id field, retaining successfully matched records."
    profile = {
        "inputs": [
            {"input_name": f"input{index}", "path": f"input{index}.csv", "shape": [100, 2], "columns": ["entity_id", f"v{index}"]}
            for index in range(1, 4)
        ],
        "cross_table_relationships": [
            _relationship("input1", "input2", "entity_id", "entity_id", estimated_rows=80),
            _relationship("input1", "input3", "entity_id", "entity_id", estimated_rows=500, left_distinct=20, right_distinct=20, many_to_many=True),
            _relationship("input2", "input3", "entity_id", "entity_id", estimated_rows=500, left_distinct=20, right_distinct=20, many_to_many=True),
        ],
    }
    ir = build_tabular_ir(task_objective=task, workspace_manifest=_manifest(3), data_profiling=profile)
    optimizer = build_tabular_optimizer_plan(task_objective=task, data_profiling=profile, tabular_ir=ir)
    order = optimizer["join_order_plan"][0]
    assert order["order_locked"] is True
    assert order["recommended_pair_sequence"] == []
    assert order["lock_reason"] == "public_profile_does_not_connect_every_input_with_safe_key_evidence"


def test_optimizer_locks_join_order_across_derived_rule_dependencies() -> None:
    task = (
        "Rule 1: Inner join input1 and input2 on entity_id field.\n"
        "Rule 2: Left join the result of rule 1 with input3 on entity_id field, keeping all rows from the result."
    )
    profile = {
        "inputs": [
            {"input_name": f"input{index}", "path": f"input{index}.csv", "shape": [100, 2], "columns": ["entity_id", f"v{index}"]}
            for index in range(1, 4)
        ],
        "cross_table_relationships": [
            _relationship("input1", "input2", "entity_id", "entity_id"),
            _relationship("input1", "input3", "entity_id", "entity_id"),
        ],
    }
    ir = build_tabular_ir(task_objective=task, workspace_manifest=_manifest(3), data_profiling=profile)
    optimizer = build_tabular_optimizer_plan(task_objective=task, data_profiling=profile, tabular_ir=ir)
    second = optimizer["join_order_plan"][1]
    assert second["order_locked"] is True
    assert second["reorder_scope"] == "none"
    assert second["must_execute_after"] == ["rule_1"]
    assert second["preserve_left_anchor"] is True


def test_ir_extracts_same_name_keys_from_matching_with_language() -> None:
    task = (
        "Rule 1: Use metric from input2 to fill the current table by matching entity_id and event_date "
        "with corresponding values in input2."
    )
    profile = {
        "inputs": [
            {"input_name": "input1", "path": "input1.csv", "columns": ["entity_id", "event_date", "value"]},
            {"input_name": "input2", "path": "input2.csv", "columns": ["entity_id", "event_date", "metric"]},
        ]
    }
    ir = build_tabular_ir(task_objective=task, workspace_manifest=_manifest(2), data_profiling=profile)
    binding = ir["nodes"][0]["parameters"]["join"]
    assert binding["public_left_keys"] == ["entity_id", "event_date"]
    assert binding["public_right_keys"] == ["entity_id", "event_date"]


def test_ir_uses_explicit_equality_to_bind_derived_composite_keys() -> None:
    task = (
        "Rule 1: Split full_name in input1 into first_part and second_part.\n"
        "Rule 2: Match the result of rule 1 with input2 based on first_part and second_part columns. "
        "Both first_part and second_part must exactly match."
    )
    profile = {
        "inputs": [
            {"input_name": "input1", "path": "input1.csv", "columns": ["full_name", "value"]},
            {"input_name": "input2", "path": "input2.csv", "columns": ["first_part", "second_part", "label"]},
        ]
    }
    ir = build_tabular_ir(task_objective=task, workspace_manifest=_manifest(2), data_profiling=profile)
    binding = ir["nodes"][1]["parameters"]["join"]
    assert binding["key_mode"] == "composite_same_name"
    assert binding["public_left_keys"] == ["first_part", "second_part"]
    assert binding["public_right_keys"] == ["first_part", "second_part"]


def test_ir_preserves_explicit_left_right_column_mapping() -> None:
    task = (
        "Rule 1: Match the source_ref column in input1 with the target_ref column in input2, "
        "merge the two tables, and retain all columns."
    )
    profile = {
        "inputs": [
            {"input_name": "input1", "path": "input1.csv", "columns": ["source_ref", "value"]},
            {"input_name": "input2", "path": "input2.csv", "columns": ["target_ref", "label"]},
        ]
    }
    ir = build_tabular_ir(task_objective=task, workspace_manifest=_manifest(2), data_profiling=profile)
    binding = ir["nodes"][0]["parameters"]["join"]
    assert binding["key_mode"] == "paired_columns"
    assert binding["public_left_keys"] == ["source_ref"]
    assert binding["public_right_keys"] == ["target_ref"]
