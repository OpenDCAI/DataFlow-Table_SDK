from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pandas as pd

from processing_sdk_cc.internal.runtime.incremental_execution import (
    IncrementalStepSpec,
    _build_step_worker_payload,
    _validate_execution,
    build_incremental_plan,
    compose_final_script,
    decide_incremental_route,
    deterministic_step_code,
    optimize_incremental_steps,
    requires_original_value_access,
    validate_step_code,
)
from processing_sdk_cc.internal.runtime.incremental_step_worker import _profile
from processing_sdk_cc.internal.runtime.incremental_step_worker import run as run_step_worker
from processing_sdk_cc.internal.runtime.schema_planner import build_schema_plan
from processing_sdk_cc.internal.runtime.tabular_ir import build_tabular_ir


def _ir() -> dict:
    return {
        "modality": "csv",
        "nodes": [
            {
                "node_id": "rule_1",
                "source_rule": "rule_1",
                "source_text": "Uppercase label in input1.",
                "dependencies": ["input1"],
                "operations": ["map_values"],
                "primary_operation": "map_values",
                "rowset_semantics": "row_preserving",
                "cardinality_expectation": "equal",
            },
            {
                "node_id": "rule_2",
                "source_rule": "rule_2",
                "source_text": "Keep rows with value greater than one.",
                "dependencies": ["rule_1"],
                "operations": ["filter"],
                "primary_operation": "filter",
                "rowset_semantics": "row_reducing",
                "cardinality_expectation": "less_or_equal",
            },
            {
                "node_id": "rule_3",
                "source_rule": "rule_3",
                "source_text": "Create doubled from value.",
                "dependencies": ["rule_2"],
                "operations": ["derive"],
                "primary_operation": "derive",
                "rowset_semantics": "row_preserving",
                "cardinality_expectation": "equal",
            },
            {
                "node_id": "rule_4",
                "source_rule": "rule_4",
                "source_text": "Project label and doubled.",
                "dependencies": ["rule_3"],
                "operations": ["project"],
                "primary_operation": "project",
                "rowset_semantics": "row_preserving",
                "cardinality_expectation": "equal",
            },
        ],
    }


def test_incremental_route_targets_complex_csv_and_leaves_small_direct() -> None:
    enabled = decide_incremental_route(tabular_ir=_ir(), model="openai/gpt-oss-120b", mode="auto")
    assert enabled.enabled is True
    small_ir = {"modality": "csv", "nodes": _ir()["nodes"][:1]}
    direct = decide_incremental_route(tabular_ir=small_ir, model="openai/gpt-oss-120b", mode="auto")
    assert direct.enabled is False
    assert direct.reason == "single_node_direct_route"
    single_join = decide_incremental_route(
        tabular_ir={
            "modality": "csv",
            "nodes": [_plan_node("rule_1", "Join input1 and input2.", ["input1", "input2"], "join")],
        },
        model="openai/gpt-oss-120b",
        mode="auto",
    )
    assert single_join.enabled is False
    assert single_join.reason == "single_node_direct_route"
    single_projection = decide_incremental_route(
        tabular_ir={
            "modality": "csv",
            "nodes": [_plan_node("rule_1", "Select id and amount.", ["input1"], "project")],
        },
        model="openai/gpt-oss-120b",
        mode="auto",
    )
    assert single_projection.enabled is True
    assert single_projection.reason == "deterministic_structural_candidate"
    workbook = decide_incremental_route(
        tabular_ir={"modality": "xlsx", "nodes": _ir()["nodes"]},
        model="openai/gpt-oss-120b",
        mode="force",
    )
    assert workbook.enabled is False
    assert workbook.reason == "csv_only_initial_route"


def test_incremental_plan_routes_simple_nodes_to_fast_model_and_keeps_barriers() -> None:
    steps = build_incremental_plan(
        tabular_ir=_ir(),
        optimizer_plan={"logical_plan": []},
        primary_model="openai/gpt-oss-120b",
        fast_model="openai/gpt-oss-20b",
    )
    assert [step.state_id for step in steps] == ["input1", "rule_1", "rule_2", "rule_3"]
    assert steps[0].model == "openai/gpt-oss-20b"
    assert steps[1].model == "openai/gpt-oss-120b"
    assert steps[1].barrier is True
    assert steps[2].model == "openai/gpt-oss-20b"
    assert steps[3].barrier is True


def test_incremental_physical_optimizer_fuses_only_linear_compatible_nodes() -> None:
    logical = build_incremental_plan(
        tabular_ir=_ir(),
        optimizer_plan={"logical_plan": []},
        primary_model="openai/gpt-oss-120b",
        fast_model="openai/gpt-oss-120b",
    )

    physical = optimize_incremental_steps(logical, max_fused_nodes=3)

    assert len(logical) == 4
    assert len(physical) == 2
    assert physical[0].logical_node_ids == ["rule_1", "rule_2", "rule_3"]
    assert physical[0].node_id == "rule_3"
    assert physical[0].state_id == "input1"
    assert physical[0].model == "openai/gpt-oss-120b"
    assert physical[1].logical_node_ids == ["rule_4"]


def test_incremental_physical_optimizer_caps_small_models_at_two_rules() -> None:
    logical = build_incremental_plan(
        tabular_ir=_ir(),
        optimizer_plan={"logical_plan": []},
        primary_model="openai/gpt-oss-20b",
        fast_model="openai/gpt-oss-20b",
    )

    physical = optimize_incremental_steps(logical, max_fused_nodes=3)

    assert [step.logical_node_ids for step in physical] == [
        ["rule_1", "rule_2"],
        ["rule_3", "rule_4"],
    ]


def test_incremental_physical_optimizer_does_not_combine_multiple_side_tables() -> None:
    logical = _build_steps(
        [
            _plan_node("rule_1", "Map input2 onto input1.", ["input1", "input2"], "map_values"),
            _plan_node("rule_2", "Map input3 onto rule 1.", ["rule_1", "input3"], "map_values"),
        ]
    )
    for step in logical:
        step.model = "openai/gpt-oss-120b"

    physical = optimize_incremental_steps(logical, max_fused_nodes=3)

    assert [step.logical_node_ids for step in physical] == [["rule_1"], ["rule_2"]]


def test_incremental_physical_optimizer_preserves_branch_checkpoints() -> None:
    logical = _build_steps(
        [
            _plan_node("rule_1", "Standardize input1.", ["input1"], "map_values"),
            _plan_node("rule_2", "Derive score from rule 1.", ["rule_1"], "derive"),
            _plan_node("rule_3", "Format label from rule 1.", ["rule_1"], "format"),
        ]
    )

    physical = optimize_incremental_steps(logical, max_fused_nodes=3)

    assert [step.logical_node_ids for step in physical] == [["rule_1"], ["rule_2"], ["rule_3"]]


def test_step_worker_payload_loads_only_declared_inputs_and_dependencies(tmp_path: Path) -> None:
    step = IncrementalStepSpec(
        index=2,
        node_id="rule_2",
        source_rule="rule_2",
        source_text="Use input2 to enrich rule 1.",
        dependencies=["rule_1", "input2"],
        state_id="rule_1",
        input_ids=["input2"],
        operations=["map_values"],
        primary_operation="map_values",
        barrier=False,
        model="model",
        ir_node={},
        optimizer_node={},
    )
    manifest = [
        {"input_index": 1, "workspace_path": str(tmp_path / "input1.csv")},
        {"input_index": 2, "workspace_path": str(tmp_path / "input2.csv")},
        {"input_index": 3, "workspace_path": str(tmp_path / "input3.csv")},
    ]
    payload = _build_step_worker_payload(
        step=step,
        code_path=tmp_path / "step.py",
        checkpoint_path=tmp_path / "out.pkl",
        report_path=tmp_path / "report.json",
        workspace_manifest=manifest,
        dependency_checkpoints={
            "rule_1": tmp_path / "rule1.pkl",
            "unrelated": tmp_path / "unrelated.pkl",
        },
    )

    assert payload["inputs"] == {"input2": str(tmp_path / "input2.csv")}
    assert payload["deps"] == {"rule_1": str(tmp_path / "rule1.pkl")}


def test_resolved_projection_is_lowered_without_a_model_call() -> None:
    step = IncrementalStepSpec(
        index=1,
        node_id="rule_1",
        source_rule="rule_1",
        source_text="Select id and amount in that order.",
        dependencies=["input1"],
        state_id="input1",
        input_ids=["input1"],
        operations=["project"],
        primary_operation="project",
        barrier=True,
        model="openai/gpt-oss-120b",
        ir_node={"rowset_semantics": "row_preserving", "cardinality_expectation": "equal"},
        optimizer_node={
            "schema_contract": {
                "schema_status": "resolved",
                "ordered_schema_after": ["id", "amount"],
            }
        },
        logical_node_ids=["rule_1"],
    )

    lowered = deterministic_step_code(step)

    assert lowered is not None
    code, reason = lowered
    assert reason == "resolved_schema_projection"
    assert "state.loc[:, ordered_columns]" in code
    assert validate_step_code(code, allowed_input_ids=["input1"]) == []


def _plan_node(node_id: str, text: str, dependencies: list[str], operation: str = "transform") -> dict:
    return {
        "node_id": node_id,
        "source_rule": node_id,
        "source_text": text,
        "dependencies": dependencies,
        "operations": [operation],
        "primary_operation": operation,
    }


def _build_steps(nodes: list[dict], optimizer_plan: dict | None = None) -> list[IncrementalStepSpec]:
    return build_incremental_plan(
        tabular_ir={"modality": "csv", "nodes": nodes},
        optimizer_plan=optimizer_plan or {"logical_plan": []},
        primary_model="openai/gpt-oss-120b",
        fast_model="openai/gpt-oss-20b",
    )


def test_incremental_plan_binds_repeated_raw_target_to_latest_version() -> None:
    nodes = [
        _plan_node("rule_1", "Correct anomalous age values in input1.", ["input1"]),
        _plan_node("rule_2", "Correct negative duration values in input1.", ["input1"]),
        _plan_node(
            "rule_3",
            "Filter input1 based on the allowed-value list in input2.",
            ["input1", "input2"],
            "filter",
        ),
    ]
    optimizer = {
        "logical_plan": [
            {
                "node_id": "rule_3",
                "schema_contract": {
                    "current_input": "input2",
                    "side_inputs": ["input1"],
                    "ordered_schema_after": ["allowed_value"],
                    "schema_status": "resolved",
                },
            }
        ]
    }
    steps = _build_steps(nodes, optimizer)

    assert [step.state_id for step in steps] == ["input1", "rule_1", "rule_2"]
    assert steps[1].dependencies == ["rule_1"]
    assert steps[2].dependencies == ["rule_2", "input2"]
    assert steps[2].input_ids == ["input2"]
    assert steps[2].binding_metadata["latest_version_substitutions"] == {"input1": "rule_2"}
    assert steps[2].binding_metadata["canonical_root"] == "input1"
    schema = steps[2].optimizer_node["schema_contract"]
    assert schema["current_input"] == "rule_2"
    assert schema["schema_status"] == "runtime_profile_required_after_lineage_rebind"
    assert "ordered_schema_after" not in schema


def test_incremental_plan_explicit_raw_state_bypasses_latest_version() -> None:
    steps = _build_steps(
        [
            _plan_node("rule_1", "Correct anomalous values in input1.", ["input1"]),
            _plan_node("rule_2", "Re-read the raw input1 and filter rows with valid ids.", ["input1"], "filter"),
        ]
    )

    assert steps[1].state_id == "input1"
    assert steps[1].dependencies == ["input1"]
    assert steps[1].binding_metadata["raw_state_inputs"] == ["input1"]
    assert steps[1].binding_metadata["latest_version_substitutions"] == {}


def test_incremental_plan_explicit_source_state_bypasses_latest_version() -> None:
    steps = _build_steps(
        [
            _plan_node("rule_1", "Correct anomalous values in input1.", ["input1"]),
            _plan_node("rule_2", "Filter the source input1 to valid identifiers.", ["input1"], "filter"),
        ]
    )

    assert steps[1].state_id == "input1"
    assert steps[1].dependencies == ["input1"]
    assert steps[1].binding_metadata["raw_state_inputs"] == ["input1"]
    assert steps[1].binding_metadata["latest_version_substitutions"] == {}


def test_incremental_plan_keeps_latest_state_and_adds_raw_original_value_access() -> None:
    steps = _build_steps(
        [
            _plan_node("rule_1", "Correct anomalous score values in input1.", ["input1"]),
            _plan_node(
                "rule_2",
                "Recalculate score in the result of rule 1 based on original score values.",
                ["rule_1"],
            ),
        ]
    )

    assert steps[1].state_id == "rule_1"
    assert steps[1].dependencies == ["rule_1", "input1"]
    assert steps[1].input_ids == ["input1"]
    assert steps[1].binding_metadata["raw_access_inputs"] == ["input1"]


def test_incremental_plan_keeps_latest_state_and_adds_source_value_access() -> None:
    steps = _build_steps(
        [
            _plan_node("rule_1", "Correct anomalous score values in input1.", ["input1"]),
            _plan_node(
                "rule_2",
                "Recalculate score in the result of rule 1 using source score values.",
                ["rule_1"],
            ),
        ]
    )

    assert steps[1].state_id == "rule_1"
    assert steps[1].dependencies == ["rule_1", "input1"]
    assert steps[1].input_ids == ["input1"]
    assert steps[1].binding_metadata["raw_access_inputs"] == ["input1"]


def test_incremental_plan_keeps_independent_input_branches_separate() -> None:
    steps = _build_steps(
        [
            _plan_node("rule_1", "Normalize values in input1.", ["input1"]),
            _plan_node("rule_2", "Normalize values in input2.", ["input2"]),
            _plan_node("rule_3", "Filter input1 to active rows.", ["input1"], "filter"),
            _plan_node("rule_4", "Sort input2 by timestamp.", ["input2"], "sort"),
        ]
    )

    assert [step.state_id for step in steps] == ["input1", "input2", "rule_1", "rule_2"]
    assert steps[2].dependencies == ["rule_1"]
    assert steps[3].dependencies == ["rule_2"]


def test_incremental_plan_reconverges_independent_input_versions_at_join() -> None:
    steps = _build_steps(
        [
            _plan_node("rule_1", "Clean identifier values in input1.", ["input1"]),
            _plan_node("rule_2", "Clean identifier values in input2.", ["input2"]),
            _plan_node(
                "rule_3",
                "Join input1 and input2 by identifier, keeping all columns from input1.",
                ["input1", "input2"],
                "join",
            ),
            _plan_node("rule_4", "Filter input1 to rows with active status.", ["input1"], "filter"),
        ]
    )

    assert steps[2].dependencies == ["rule_1", "rule_2"]
    assert steps[2].state_id == "rule_1"
    assert steps[2].binding_metadata["lineage_roots"] == ["input1", "input2"]
    assert steps[2].binding_metadata["canonical_root"] == "input1"
    assert steps[3].dependencies == ["rule_3"]
    assert steps[3].state_id == "rule_3"


def test_incremental_plan_rebinds_all_join_lineage_roots_after_reconvergence() -> None:
    steps = _build_steps(
        [
            _plan_node("rule_1", "Clean identifier values in input1.", ["input1"]),
            _plan_node("rule_2", "Clean identifier values in input2.", ["input2"]),
            _plan_node(
                "rule_3",
                "Join input1 and input2 by identifier, keeping all columns from input1.",
                ["input1", "input2"],
                "join",
            ),
            _plan_node("rule_4", "Filter input2 to active rows.", ["input2"], "filter"),
            _plan_node("rule_5", "Sort input1 by timestamp.", ["input1"], "sort"),
        ]
    )

    assert steps[2].binding_metadata["state_lineage_roots"] == ["input1"]
    assert steps[2].binding_metadata["output_lineage_roots"] == ["input1", "input2"]
    assert steps[2].binding_metadata["lineage_rebound"] is True
    assert steps[3].state_id == "rule_3"
    assert steps[4].state_id == "rule_4"
    assert steps[4].binding_metadata["state_lineage_roots"] == ["input1", "input2"]


def test_incremental_plan_rebinds_append_and_pivot_lineage() -> None:
    steps = _build_steps(
        [
            _plan_node("rule_1", "Clean identifier values in input1.", ["input1"]),
            _plan_node("rule_2", "Clean identifier values in input2.", ["input2"]),
            _plan_node("rule_3", "Append input1 and input2 by rows.", ["input1", "input2"], "append"),
            _plan_node("rule_4", "Pivot input2 by category.", ["input2"], "pivot"),
            _plan_node("rule_5", "Filter input1 to active rows.", ["input1"], "filter"),
        ]
    )

    assert steps[2].binding_metadata["output_lineage_roots"] == ["input1", "input2"]
    assert steps[3].state_id == "rule_3"
    assert steps[3].binding_metadata["output_lineage_roots"] == ["input1", "input2"]
    assert steps[4].state_id == "rule_4"


def test_incremental_plan_rebinds_concat_lineage_to_latest_input_versions() -> None:
    steps = _build_steps(
        [
            _plan_node("rule_1", "Clean values in input1.", ["input1"]),
            _plan_node("rule_2", "Clean values in input2.", ["input2"]),
            _plan_node(
                "rule_3",
                "Concatenate input1 and input2 by column order.",
                ["input1", "input2"],
                "concat_columns",
            ),
            _plan_node("rule_4", "Filter input2 to active rows.", ["input2"], "filter"),
        ]
    )

    assert steps[2].dependencies == ["rule_1", "rule_2"]
    assert steps[2].binding_metadata["output_lineage_roots"] == ["input1", "input2"]
    assert steps[3].state_id == "rule_3"


def test_incremental_plan_explicit_old_branch_overrides_global_latest_cursor() -> None:
    steps = _build_steps(
        [
            _plan_node("rule_1", "Clean input1.", ["input1"]),
            _plan_node("rule_2", "Normalize input1.", ["input1"]),
            _plan_node("rule_3", "Filter the result of rule 1 to active rows.", ["rule_1"], "filter"),
            _plan_node("rule_4", "Sort input1 by timestamp.", ["input1"], "sort"),
        ]
    )

    assert steps[2].state_id == "rule_1"
    assert steps[2].dependencies == ["rule_1"]
    assert steps[3].state_id == "rule_3"
    assert steps[3].dependencies == ["rule_3"]


def test_incremental_plan_keeps_mapping_table_as_raw_side_input() -> None:
    nodes = [
        _plan_node("rule_1", "Clean status values in input1.", ["input1"]),
        _plan_node(
            "rule_2",
            "According to the mapping in input2, convert status column values in input1.",
            ["input2", "input1"],
            "map_values",
        ),
    ]
    optimizer = {
        "logical_plan": [
            {"node_id": "rule_2", "schema_contract": {"current_input": "input2", "schema_status": "resolved"}}
        ]
    }
    steps = _build_steps(nodes, optimizer)

    assert steps[1].state_id == "rule_1"
    assert steps[1].dependencies == ["input2", "rule_1"]
    assert steps[1].input_ids == ["input2"]
    assert steps[1].binding_metadata["canonical_root"] == "input1"


def test_schema_planner_binds_mapping_target_as_current_input() -> None:
    tabular_ir = {
        "modality": "csv",
        "nodes": [
            {
                "node_id": "rule_1",
                "source_rule": "rule_1",
                "source_text": (
                    "According to the gender mapping table in input2.csv, convert the gender "
                    "column values in input1.csv to standard format."
                ),
                "dependencies": ["input2", "input1"],
                "operations": ["map_values"],
                "primary_operation": "map_values",
                "columns_created": [],
                "columns_removed": [],
            }
        ],
    }
    profile = {
        "inputs": [
            {"path": "input1.csv", "columns": ["name", "gender"]},
            {"path": "input2.csv", "columns": ["original_gender", "standard_gender"]},
        ]
    }
    plan = build_schema_plan(data_profiling=profile, tabular_ir=tabular_ir)
    contract = plan["node_contracts"][0]
    assert contract["current_input"] == "input1"
    assert contract["side_inputs"] == ["input2"]


def test_tabular_ir_preserves_explicit_output_projection() -> None:
    ir = build_tabular_ir(
        task_objective=(
            "Rule 1: Sort input1 by year.\n"
            "Output file: gt.csv (with header), containing the following columns: "
            "name_company, year, age, category, outputting all rows in rule order."
        ),
        workspace_manifest=[
            {"input_index": 1, "local_name": "input1.csv", "suffix": ".csv", "sha256": "x"}
        ],
        data_profiling={"inputs": [{"path": "input1.csv", "columns": ["name_company", "year", "age", "category"]}]},
    )
    assert ir["outputs"][0]["artifact"] == "gt.csv"
    assert ir["outputs"][0]["ordered_columns"] == ["name_company", "year", "age", "category"]


def test_tabular_ir_recognizes_select_only_named_columns_as_projection() -> None:
    ir = build_tabular_ir(
        task_objective=(
            "Rule 1: Select only the customer_id and region columns from input1, in that exact order. "
            "Output file: gt.csv (with header)."
        ),
        workspace_manifest=[
            {"input_index": 1, "local_name": "input1.csv", "suffix": ".csv", "sha256": "x"}
        ],
        data_profiling={
            "inputs": [
                {
                    "path": "input1.csv",
                    "columns": ["customer_id", "region", "internal_score"],
                }
            ]
        },
    )

    node = ir["nodes"][0]
    assert node["primary_operation"] == "project"
    assert node["parameters"]["projection"]["ordered_columns"] == ["customer_id", "region"]
    assert node["parameters"]["projection"]["requested_labels"] == ["customer_id", "region"]
    schema = build_schema_plan(data_profiling={
        "inputs": [{"path": "input1.csv", "columns": ["customer_id", "region", "internal_score"]}]
    }, tabular_ir=ir)
    assert schema["final_expected_schema"] == ["customer_id", "region"]
    assert schema["final_schema_status"] == "resolved"


def test_ir_recognizes_rowwise_concatenation_and_field_projection_wording() -> None:
    ir = build_tabular_ir(
        task_objective=(
            "Rule 1: Concatenate input1 and input2 by rows, keeping all columns.\n"
            "Output file: gt.csv, including the following fields: id, amount, category."
        ),
        workspace_manifest=[
            {"input_index": 1, "local_name": "input1.csv", "suffix": ".csv"},
            {"input_index": 2, "local_name": "input2.csv", "suffix": ".csv"},
        ],
        data_profiling={
            "inputs": [
                {"path": "input1.csv", "columns": ["id", "amount"]},
                {"path": "input2.csv", "columns": ["id", "category"]},
            ]
        },
    )
    assert ir["nodes"][0]["primary_operation"] == "append"
    assert ir["nodes"][0]["cardinality_expectation"] == "non_decreasing"
    assert ir["outputs"][0]["ordered_columns"] == ["id", "amount", "category"]


def test_ir_distinguishes_column_composition_from_table_join() -> None:
    ir = build_tabular_ir(
        task_objective=(
            "Rule 1: Merge the 'name' and 'company.name' columns in input1 into a new column "
            "'profile', then delete the original 'name' and 'company.name' columns.\n"
            "Output file: gt.csv."
        ),
        workspace_manifest=[{"input_index": 1, "local_name": "input1.csv", "suffix": ".csv"}],
        data_profiling={"inputs": [{"path": "input1.csv", "columns": ["name", "company.name"]}]},
    )
    node = ir["nodes"][0]
    assert "join" not in node["operations"]
    assert node["primary_operation"] == "derive"
    assert node["columns_created"] == ["profile"]
    assert node["columns_removed"] == ["name", "company.name"]


def test_schema_planner_binds_keep_all_rule_result_as_join_current_branch() -> None:
    tabular_ir = {
        "modality": "csv",
        "nodes": [
            {
                "node_id": "rule_9",
                "source_rule": "rule_9",
                "source_text": (
                    "Merge the result of Rule 5 with the result of Rule 8 on country_code, "
                    "keeping all columns from the Rule 8 result and adding score from Rule 5."
                ),
                "dependencies": ["rule_5", "rule_8"],
                "operations": ["join"],
                "primary_operation": "join",
                "columns_created": [],
                "columns_removed": [],
                "parameters": {"join": {"retain_all_columns": False}},
            }
        ],
    }
    profile = {"inputs": []}
    # Seed rule states through profile-like input names so this unit stays
    # focused on public branch selection rather than prior node lowering.
    from processing_sdk_cc.internal.runtime.schema_planner import _forward_schema

    _, contract = _forward_schema(
        tabular_ir["nodes"][0],
        states={"rule_5": ["country_code", "score"], "rule_8": ["country_code", "owner"]},
    )
    assert contract["current_input"] == "rule_8"
    assert contract["side_inputs"] == ["rule_5"]


def test_schema_planner_preserves_unrenamed_aggregate_measures() -> None:
    plan = build_schema_plan(
        data_profiling={
            "inputs": [
                {"path": "input1.csv", "columns": ["investor", "country", "claim", "finance", "insurance"]}
            ]
        },
        tabular_ir={
            "modality": "csv",
            "nodes": [
                {
                    "node_id": "rule_1",
                    "source_rule": "rule_1",
                    "source_text": "Group by investor and country, calculate the sum of claim, finance, and insurance.",
                    "dependencies": ["input1"],
                    "operations": ["aggregate"],
                    "primary_operation": "aggregate",
                    "columns_created": [],
                    "columns_removed": [],
                    "parameters": {
                        "aggregate": {
                            "group_keys": ["investor", "country"],
                            "referenced_columns": ["investor", "country", "claim", "finance", "insurance"],
                            "aggregate_functions": ["sum"],
                        }
                    },
                }
            ],
        },
    )
    assert plan["node_contracts"][0]["ordered_schema_after"] == [
        "investor",
        "country",
        "claim",
        "finance",
        "insurance",
    ]


def test_original_value_trigger_distinguishes_lineage_from_column_deletion() -> None:
    assert requires_original_value_access("Group records based on original age values.") is True
    assert requires_original_value_access("Delete the original name and company columns.") is False


def test_strict_standard_code_mapping_rejects_unmatched_source_passthrough() -> None:
    source = "Map airport values to standard airport codes in input2."
    passthrough = """def apply_step(state, inputs, deps):
    result = state.copy()
    mapping = inputs['input2'].set_index('raw')['standard']
    result['airport'] = result['airport'].map(mapping).fillna(result['airport'])
    return result
"""
    assert "strict_mapping_replacement_restores_unmatched_source_values" in validate_step_code(
        passthrough,
        required_input_ids=["input2"],
        source_text=source,
    )
    strict = passthrough.replace(".fillna(result['airport'])", "")
    assert "strict_mapping_replacement_restores_unmatched_source_values" not in validate_step_code(
        strict,
        required_input_ids=["input2"],
        source_text=source,
    )
    assert "strict_mapping_replacement_restores_unmatched_source_values" not in validate_step_code(
        passthrough,
        required_input_ids=["input2"],
        source_text=source + " Keep other values unchanged.",
    )


def test_incremental_validator_rejects_unexpected_parse_nulls(tmp_path: Path) -> None:
    step = IncrementalStepSpec(
        index=1,
        node_id="rule_1",
        source_rule="rule_1",
        source_text="Convert departure_time to HH:MM format.",
        dependencies=["input1"],
        state_id="input1",
        input_ids=["input1"],
        operations=["format"],
        primary_operation="format",
        barrier=False,
        model="openai/gpt-oss-20b",
        ir_node={
            "rowset_semantics": "row_preserving",
            "cardinality_expectation": "equal",
            "columns_read": ["departure_time"],
        },
        optimizer_node={},
    )
    issues = _validate_execution(
        step,
        {
            "ok": True,
            "state_profile": {
                "present": True,
                "row_count": 3,
                "columns": ["departure_time"],
                "null_counts": {"departure_time": 0},
            },
            "output_profile": {
                "present": True,
                "row_count": 3,
                "columns": ["departure_time"],
                "null_counts": {"departure_time": 3},
            },
        },
        checkpoint_path=tmp_path / "missing.pkl",
        workspace_manifest=[],
    )
    assert "unexpected_new_nulls:departure_time:0->3" in issues


def test_incremental_validator_rejects_silent_column_loss_in_row_level_operation(tmp_path: Path) -> None:
    step = IncrementalStepSpec(
        index=1,
        node_id="rule_1",
        source_rule="rule_1",
        source_text="Keep rows whose score is at least 10.",
        dependencies=["input1"],
        state_id="input1",
        input_ids=["input1"],
        operations=["filter"],
        primary_operation="filter",
        barrier=True,
        model="openai/gpt-oss-120b",
        ir_node={"rowset_semantics": "filtering", "columns_removed": []},
        optimizer_node={},
    )
    issues = _validate_execution(
        step,
        {
            "ok": True,
            "state_profile": {
                "present": True,
                "row_count": 3,
                "columns": ["id", "score", "category"],
                "null_counts": {"id": 0, "score": 0, "category": 0},
            },
            "output_profile": {
                "present": True,
                "row_count": 2,
                "columns": ["id", "score"],
                "null_counts": {"id": 0, "score": 0},
            },
        },
        checkpoint_path=tmp_path / "missing.pkl",
        workspace_manifest=[],
    )
    assert "row_level_operation_dropped_columns:['category']" in issues


def test_incremental_validator_keeps_pivot_row_dimension_addressable(tmp_path: Path) -> None:
    step = IncrementalStepSpec(
        index=1,
        node_id="rule_1",
        source_rule="rule_1",
        source_text="Pivot with investor as row index and country as columns.",
        dependencies=["input1"],
        state_id="input1",
        input_ids=["input1"],
        operations=["pivot"],
        primary_operation="pivot",
        barrier=True,
        model="openai/gpt-oss-120b",
        ir_node={"rowset_semantics": "row_reducing"},
        optimizer_node={"schema_contract": {"pivot_contract": {"row_index": "investor"}}},
    )
    report = {
        "ok": True,
        "state_profile": {"present": True, "row_count": 3, "columns": ["investor", "country", "risk"]},
        "output_profile": {
            "present": True,
            "row_count": 2,
            "column_count": 2,
            "columns": ["index", "US"],
            "index_names": [""],
        },
    }
    issues = _validate_execution(
        step,
        report,
        checkpoint_path=tmp_path / "missing.pkl",
        workspace_manifest=[],
    )
    assert "pivot_row_dimension_missing_from_index_and_columns:investor" in issues
    assert "pivot_output_missing_value_columns" not in issues

    reset_report = {
        **report,
        "output_profile": {
            **report["output_profile"],
            "columns": ["investor", "A", "B"],
            "column_count": 3,
            "index_names": [""],
        },
    }
    assert _validate_execution(
        step,
        reset_report,
        checkpoint_path=tmp_path / "missing.pkl",
        workspace_manifest=[],
    ) == []


def test_incremental_worker_profile_handles_nested_cell_values() -> None:
    profile = _profile(pd.DataFrame({"id": [1, 1], "tags": [["a"], ["a"]]}))
    assert profile["duplicate_row_count"] == 1


def test_incremental_validator_rejects_mapping_side_table_column_leak(tmp_path: Path) -> None:
    step = IncrementalStepSpec(
        index=1,
        node_id="rule_1",
        source_rule="rule_1",
        source_text="Map status using input2 and keep unmatched values unchanged.",
        dependencies=["input1", "input2"],
        state_id="input1",
        input_ids=["input1", "input2"],
        operations=["map_values"],
        primary_operation="map_values",
        barrier=False,
        model="openai/gpt-oss-120b",
        ir_node={"rowset_semantics": "row_preserving", "cardinality_expectation": "equal"},
        optimizer_node={},
    )
    issues = _validate_execution(
        step,
        {
            "ok": True,
            "state_profile": {"present": True, "row_count": 2, "columns": ["id", "status"]},
            "output_profile": {
                "present": True,
                "row_count": 2,
                "columns": ["id", "status", "description"],
                "null_counts": {"id": 0, "status": 0, "description": 0},
            },
        },
        checkpoint_path=tmp_path / "missing.pkl",
        workspace_manifest=[],
    )
    assert "mapping_side_table_columns_leaked:['description']" in issues


def test_incremental_validator_rejects_all_null_join_payload(tmp_path: Path) -> None:
    step = IncrementalStepSpec(
        index=1,
        node_id="rule_1",
        source_rule="rule_1",
        source_text="Left join the current result with the lookup result on the public keys.",
        dependencies=["input1", "input2"],
        state_id="input1",
        input_ids=["input1", "input2"],
        operations=["join"],
        primary_operation="join",
        barrier=True,
        model="openai/gpt-oss-120b",
        ir_node={"rowset_semantics": "left_rows_retained_with_possible_expansion"},
        optimizer_node={},
    )
    issues = _validate_execution(
        step,
        {
            "ok": True,
            "state_profile": {
                "present": True,
                "row_count": 3,
                "columns": ["id", "amount"],
                "null_counts": {"id": 0, "amount": 0},
            },
            "output_profile": {
                "present": True,
                "row_count": 3,
                "columns": ["id", "amount", "category", "score"],
                "null_counts": {"id": 0, "amount": 0, "category": 3, "score": 3},
            },
        },
        checkpoint_path=tmp_path / "missing.pkl",
        workspace_manifest=[],
    )

    assert "join_payload_all_null:['category', 'score']" in issues


def test_incremental_validator_allows_nulls_from_strict_mapping_but_rejects_all_null_derived_column(
    tmp_path: Path,
) -> None:
    mapping_step = IncrementalStepSpec(
        index=1,
        node_id="rule_1",
        source_rule="rule_1",
        source_text="Map airport values to standard airport codes in input2.",
        dependencies=["input1", "input2"],
        state_id="input1",
        input_ids=["input1", "input2"],
        operations=["map_values"],
        primary_operation="map_values",
        barrier=False,
        model="openai/gpt-oss-120b",
        ir_node={"rowset_semantics": "row_preserving", "columns_read": ["airport"]},
        optimizer_node={},
    )
    base_report = {
        "ok": True,
        "state_profile": {
            "present": True,
            "row_count": 3,
            "columns": ["airport"],
            "null_counts": {"airport": 0},
        },
        "output_profile": {
            "present": True,
            "row_count": 3,
            "columns": ["airport"],
            "null_counts": {"airport": 2},
        },
    }
    issues = _validate_execution(
        mapping_step,
        base_report,
        checkpoint_path=tmp_path / "missing.pkl",
        workspace_manifest=[],
    )
    assert not any(item.startswith("unexpected_new_nulls") for item in issues)

    derive_step = IncrementalStepSpec(
        **{
            **mapping_step.__dict__,
            "source_text": "Create risk_score from claim and finance.",
            "operations": ["derive"],
            "primary_operation": "derive",
            "ir_node": {
                "rowset_semantics": "row_preserving",
                "columns_created": ["risk_score"],
                "columns_read": ["claim", "finance"],
            },
        }
    )
    derive_report = {
        "ok": True,
        "state_profile": {
            "present": True,
            "row_count": 2,
            "columns": ["claim", "finance"],
            "null_counts": {"claim": 0, "finance": 0},
        },
        "output_profile": {
            "present": True,
            "row_count": 2,
            "columns": ["claim", "finance", "risk_score"],
            "null_counts": {"claim": 0, "finance": 0, "risk_score": 2},
        },
    }
    derive_issues = _validate_execution(
        derive_step,
        derive_report,
        checkpoint_path=tmp_path / "missing.pkl",
        workspace_manifest=[],
    )
    assert "created_column_all_null:risk_score" in derive_issues


def test_step_static_contract_blocks_io_and_extra_module_code() -> None:
    good = """import pandas as pd
def apply_step(state, inputs, deps):
    result = state.copy()
    result['x'] = pd.to_numeric(result['x'])
    return result
"""
    assert validate_step_code(good) == []
    bad = """import os
HELPER = 1
def apply_step(state, inputs, deps):
    pd.read_csv('gold.csv')
    return state
"""
    issues = validate_step_code(bad)
    assert "forbidden_import:os" in issues
    assert "forbidden_top_level_statement:Assign" in issues
    assert "forbidden_io_call:read_csv" in issues
    wrong_side_dict = """def apply_step(state, inputs, deps):
    mapping = deps.get('input2')
    return state.copy()
"""
    assert "declared_side_input_not_consumed:input2" in validate_step_code(
        wrong_side_dict,
        required_input_ids=["input2"],
    )
    undeclared_access = """def apply_step(state, inputs, deps):
    result = state.copy()
    result['value'] = inputs['input1']['value']
    result['other'] = deps.get('rule_9')['other']
    return result
"""
    undeclared_issues = validate_step_code(
        undeclared_access,
        allowed_input_ids=["input4"],
        allowed_dependency_ids=["rule_5"],
    )
    assert "undeclared_raw_input_access:input1" in undeclared_issues
    assert "undeclared_dependency_access:rule_9" in undeclared_issues
    assert "original_value_rule_must_access_raw_inputs" in validate_step_code(
        "def apply_step(state, inputs, deps):\n    return state.copy()\n",
        original_value_required=True,
    )


def test_worker_checkpoint_and_composed_script_are_equivalent(tmp_path: Path) -> None:
    input_dir = tmp_path / "input"
    input_dir.mkdir()
    source = pd.DataFrame({"label": ["a", "b", "c"], "value": [1, 2, 3]})
    source.to_csv(input_dir / "input.csv", index=False)
    manifest = [
        {
            "input_index": 1,
            "local_name": "input.csv",
            "workspace_path": str(input_dir / "input.csv"),
            "suffix": ".csv",
        }
    ]
    steps = build_incremental_plan(
        tabular_ir=_ir(),
        optimizer_plan={"logical_plan": []},
        primary_model="openai/gpt-oss-120b",
        fast_model="openai/gpt-oss-20b",
    )
    codes = {
        "rule_1": """def apply_step(state, inputs, deps):
    result = state.copy()
    result['label'] = result['label'].str.upper()
    return result
""",
        "rule_2": """def apply_step(state, inputs, deps):
    return state.loc[state['value'] > 1].copy()
""",
        "rule_3": """def apply_step(state, inputs, deps):
    result = state.copy()
    result['doubled'] = result['value'] * 2
    return result
""",
        "rule_4": """def apply_step(state, inputs, deps):
    return state[['label', 'doubled']].copy()
""",
    }
    dependency_paths: dict[str, str] = {}
    for step in steps:
        step_dir = tmp_path / step.node_id
        step_dir.mkdir()
        code_path = step_dir / "step.py"
        code_path.write_text(codes[step.node_id], encoding="utf-8")
        output_path = step_dir / "checkpoint.pkl"
        report_path = step_dir / "report.json"
        spec_path = step_dir / "spec.json"
        spec_path.write_text(
            json.dumps(
                {
                    "node_id": step.node_id,
                    "state_id": step.state_id,
                    "code_path": str(code_path),
                    "output_path": str(output_path),
                    "report_path": str(report_path),
                    "inputs": {"input1": str(input_dir / "input.csv")},
                    "deps": dependency_paths,
                }
            ),
            encoding="utf-8",
        )
        assert run_step_worker(spec_path) == 0
        dependency_paths[step.node_id] = str(output_path)
    checkpoint_result = pd.read_pickle(dependency_paths["rule_4"])
    script = compose_final_script(
        steps=steps,
        code_by_node=codes,
        workspace_manifest=manifest,
        output_contract={"artifact": "gt.csv", "ordered_columns": ["label", "doubled"]},
    )
    script_path = tmp_path / "solution.py"
    script_path.write_text(script, encoding="utf-8")
    output_dir = tmp_path / "output"
    completed = subprocess.run(
        [
            sys.executable,
            str(script_path),
            "--input",
            str(input_dir),
            "--output_path_dir",
            str(output_dir),
        ],
        text=True,
        capture_output=True,
        timeout=30,
    )
    assert completed.returncode == 0, completed.stderr
    final_result = pd.read_csv(output_dir / "gt.csv")
    pd.testing.assert_frame_equal(final_result, checkpoint_result.reset_index(drop=True))
