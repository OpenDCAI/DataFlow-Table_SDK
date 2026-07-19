from __future__ import annotations

from pathlib import Path

import pandas as pd

from processing_sdk_cc.internal.runtime.plan_guard import _bind_merges_to_ir_nodes, review_plan_conformance
from processing_sdk_cc.internal.runtime.public_profile import build_public_profile
from processing_sdk_cc.internal.runtime.schema_planner import build_schema_plan
from processing_sdk_cc.internal.runtime.tabular_ir import build_tabular_ir
from processing_sdk_cc.internal.runtime.tabular_optimizer import build_tabular_optimizer_plan


def _manifest(*paths: Path) -> list[dict[str, object]]:
    return [
        {
            "input_index": index,
            "workspace_path": str(path),
            "local_name": path.name,
            "suffix": path.suffix,
            "sha256": str(index) * 64,
        }
        for index, path in enumerate(paths, start=1)
    ]


def test_merge_binding_prefers_leading_rule_label_over_referenced_rules() -> None:
    script = """# Rule 1: Join input1 and input2.
first = input1.merge(input2, on='id', how='inner')
# Rule 2: Join input3 and input4.
second = input3.merge(input4, on='id', how='outer')
# Rule 3: Merge rule2 result with rule1 result.
third = second.merge(first, on='id', how='left')
"""
    merges = [
        {"line": 2},
        {"line": 4},
        {"line": 6},
    ]
    nodes = [{"node_id": f"rule_{index}"} for index in range(1, 4)]
    bindings = _bind_merges_to_ir_nodes(script, merges, nodes)
    assert [item[1]["node_id"] for item in bindings] == ["rule_1", "rule_2", "rule_3"]


def test_public_profile_exposes_key_null_parseability_and_join_cost(tmp_path: Path) -> None:
    left = tmp_path / "input1.csv"
    right = tmp_path / "input2.csv"
    pd.DataFrame(
        {
            "customer_id": ["A", "B", "C", "D"],
            "amount": [1, 2, None, 4],
            "when": ["2026-01-01", "2026-01-02", "", "2026-01-04"],
        }
    ).to_csv(left, index=False)
    pd.DataFrame({"client_id": ["A", "B", "C", "D"], "label": ["a", "b", "c", "d"]}).to_csv(
        right, index=False
    )
    profile = build_public_profile(
        _manifest(left, right),
        task_objective="Merge input1 and input2 based on the customer_id and client_id columns.",
    )

    first = profile["inputs"][0]
    columns = {item["name"]: item for item in first["column_profiles"]}
    assert columns["customer_id"]["key_likelihood"] > 0.8
    assert columns["amount"]["null_count"] == 1
    assert columns["when"]["parseability"]["datetime"] >= 0.75
    relation = next(
        item
        for item in profile["cross_table_relationships"]
        if item["left_column"] == "customer_id" and item["right_column"] == "client_id"
    )
    assert relation["estimated_inner_rows"] == 4
    assert relation["left_unique"] is True
    assert relation["right_unique"] is True


def test_public_profile_handles_boolean_numeric_summary(tmp_path: Path) -> None:
    path = tmp_path / "input1.csv"
    pd.DataFrame({"flag": [True, False, True], "id": [1, 2, 3]}).to_csv(path, index=False)
    profile = build_public_profile(_manifest(path))
    columns = {item["name"]: item for item in profile["inputs"][0]["column_profiles"]}
    assert columns["flag"]["numeric_summary"]["min"] == 0.0
    assert columns["flag"]["numeric_summary"]["max"] == 1.0


def test_public_profile_reports_decimal_scale_without_prescribing_rounding(tmp_path: Path) -> None:
    path = tmp_path / "input1.csv"
    pd.DataFrame({"score": [90.58, 89.92, 88.0, 87.25]}).to_csv(path, index=False)
    profile = build_public_profile(_manifest(path))
    column = profile["inputs"][0]["column_profiles"][0]
    scale = column["numeric_summary"]["decimal_scale"]
    assert scale["dominant_non_integer_decimal_places"] == 2
    assert "rounding still requires" in scale["policy"]


def test_ir_preserves_numbered_dependencies_grain_and_projection_semantics() -> None:
    task = """Processing rules:
Rule 1: Match rows in input1 and input2 based on the id column, retaining all columns from both inputs.
Rule 2: Group the result of rule 1 by region and calculate the average of amount.
Rule 3: Sort the result of rule 2 by region ascending.
Output file: gt.csv.
"""
    profile = {
        "inputs": [
            {"path": "input1.csv", "columns": ["id", "region", "amount"]},
            {"path": "input2.csv", "columns": ["id", "label"]},
        ]
    }
    ir = build_tabular_ir(
        task_objective=task,
        workspace_manifest=[
            {"input_index": 1, "local_name": "input1.csv", "suffix": ".csv"},
            {"input_index": 2, "local_name": "input2.csv", "suffix": ".csv"},
        ],
        data_profiling=profile,
    )

    assert [node["primary_operation"] for node in ir["nodes"]] == ["join", "aggregate", "sort"]
    assert ir["nodes"][1]["dependencies"] == ["rule_1"]
    assert ir["nodes"][1]["grain_after"] == "group_or_pivot_grain"
    assert ir["nodes"][0]["parameters"]["join"]["row_retention"] == "unspecified"
    assert all(node["can_reorder"] is False for node in ir["nodes"])


def test_aggregate_summary_field_list_defines_post_aggregate_schema() -> None:
    task = """Processing rules:
Rule 1: Group input1 by country and method, calculate the average score, average altitude, and count for each group, generating a summary table with five fields: country, method, avg_score, avg_altitude, count.
Output file: gt.csv.
"""
    profile = {
        "inputs": [
            {
                "path": "input1.csv",
                "input_name": "input1",
                "columns": ["country", "method", "score", "altitude"],
            }
        ]
    }
    ir = build_tabular_ir(
        task_objective=task,
        workspace_manifest=[{"input_index": 1, "local_name": "input1.csv", "suffix": ".csv"}],
        data_profiling=profile,
    )
    aggregate = ir["nodes"][0]["parameters"]["aggregate"]
    assert aggregate["declared_output_columns"] == [
        "country",
        "method",
        "avg_score",
        "avg_altitude",
        "count",
    ]
    schema = build_schema_plan(data_profiling=profile, tabular_ir=ir)
    assert schema["node_contracts"][0]["ordered_schema_after"] == [
        "country",
        "method",
        "avg_score",
        "avg_altitude",
        "count",
    ]


def test_ir_recognizes_common_filter_join_and_final_projection_phrasing() -> None:
    task = """Processing rules:
Rule 1: Keep records where the average popularity is greater than 60 in input1.
Rule 2: Perform entity matching and merging between the result of rule 1 and input2 based on artist names.
Rule 3: Final output should contain the following columns in order: artist, popularity, country.
Output file: gt.csv.
"""
    profile = {
        "inputs": [
            {"path": "input1.csv", "input_name": "input1", "columns": ["artist", "popularity"]},
            {"path": "input2.csv", "input_name": "input2", "columns": ["artist", "country"]},
        ]
    }
    ir = build_tabular_ir(
        task_objective=task,
        workspace_manifest=[
            {"input_index": 1, "local_name": "input1.csv", "suffix": ".csv"},
            {"input_index": 2, "local_name": "input2.csv", "suffix": ".csv"},
        ],
        data_profiling=profile,
    )
    assert [node["primary_operation"] for node in ir["nodes"]] == ["filter", "join", "project"]
    assert ir["nodes"][2]["parameters"]["projection"]["ordered_columns"] == [
        "artist",
        "popularity",
        "country",
    ]


def test_aggregate_parser_recognizes_named_output_language_variants() -> None:
    variants = [
        (
            "Group input1 by sex, calculate average injury and total weight, "
            "generating intermediate results with columns sex, avg_injury, total_weight.",
            ["sex", "avg_injury", "total_weight"],
        ),
        (
            "Group input1 by loc and rep and calculate average yield, maximum rate, and minimum linrate. "
            "The aggregated column names are avg_yield, max_rate, and min_linrate respectively.",
            ["avg_yield", "max_rate", "min_linrate"],
        ),
        (
            "Group input1 by state and calculate average speed and sum birds, "
            "the result contains four columns: state, avg_speed, total_birds, incident_count.",
            ["state", "avg_speed", "total_birds", "incident_count"],
        ),
    ]
    for rule, expected in variants:
        task = f"Rule 1: {rule}\nOutput file: gt.csv."
        profile = {
            "inputs": [
                {
                    "path": "input1.csv",
                    "input_name": "input1",
                    "columns": [
                        "sex",
                        "injury",
                        "weight",
                        "loc",
                        "rep",
                        "yield",
                        "rate",
                        "linrate",
                        "state",
                        "speed",
                        "birds",
                    ],
                }
            ]
        }
        ir = build_tabular_ir(
            task_objective=task,
            workspace_manifest=[{"input_index": 1, "local_name": "input1.csv", "suffix": ".csv"}],
            data_profiling=profile,
        )
        assert ir["nodes"][0]["parameters"]["aggregate"]["declared_output_columns"] == expected


def _optimizer_fixture() -> tuple[dict, dict]:
    task = """Processing rules:
Rule 1: Merge input1 and input2 based on the customer_id and client_id columns, retaining all matched records.
Output file: gt.csv.
"""
    profile = {
        "inputs": [
            {"path": "input1.csv", "input_name": "input1", "columns": ["customer_id", "region"]},
            {"path": "input2.csv", "input_name": "input2", "columns": ["client_id", "region"]},
        ],
        "cross_table_relationships": [
            {
                "left_input": "input1",
                "right_input": "input2",
                "left_column": "region",
                "right_column": "region",
                "left_overlap_coverage": 1.0,
                "right_overlap_coverage": 1.0,
                "left_rows": 100000,
                "right_rows": 100000,
                "left_distinct": 4,
                "right_distinct": 4,
                "left_unique": False,
                "right_unique": False,
                "estimated_inner_rows": 2_500_000_000,
                "estimated_materialized_bytes_lower_bound": 160_000_000_000,
                "many_to_many": True,
            },
            {
                "left_input": "input1",
                "right_input": "input2",
                "left_column": "customer_id",
                "right_column": "client_id",
                "left_overlap_coverage": 0.99,
                "right_overlap_coverage": 0.99,
                "left_rows": 100000,
                "right_rows": 100000,
                "left_distinct": 100000,
                "right_distinct": 100000,
                "left_unique": True,
                "right_unique": True,
                "estimated_inner_rows": 99000,
                "estimated_materialized_bytes_lower_bound": 6_336_000,
                "many_to_many": False,
            },
        ],
    }
    ir = build_tabular_ir(
        task_objective=task,
        workspace_manifest=[
            {"input_index": 1, "local_name": "input1.csv", "suffix": ".csv"},
            {"input_index": 2, "local_name": "input2.csv", "suffix": ".csv"},
        ],
        data_profiling=profile,
    )
    optimizer = build_tabular_optimizer_plan(task_objective=task, data_profiling=profile, tabular_ir=ir)
    return ir, optimizer


def test_optimizer_prefers_public_semantic_key_over_low_cardinality_shared_column() -> None:
    _, optimizer = _optimizer_fixture()
    join = optimizer["logical_plan"][0]
    selected = join["selected_public_binding"]
    assert (selected["left_column"], selected["right_column"]) == ("customer_id", "client_id")
    assert join["physical_plan"]["risk"]["level"] == "low"
    assert optimizer["policy"]["cost_cannot_override_semantics"] is True


def test_plan_guard_blocks_unguarded_high_cardinality_merge(tmp_path: Path) -> None:
    ir, optimizer = _optimizer_fixture()
    # Simulate a model ignoring the selected public keys and joining on a
    # low-cardinality shared attribute.
    script = tmp_path / "solution.py"
    script.write_text(
        "import pandas as pd\n"
        "left = pd.read_csv('input1.csv')\n"
        "right = pd.read_csv('input2.csv')\n"
        "out = left.merge(right, on='region', how='inner')\n"
        "out.to_csv('gt.csv', index=False)\n",
        encoding="utf-8",
    )
    report = review_plan_conformance(
        script_path=script,
        operation_plan=[{"node_id": "rule_1", "operation": "join"}],
        tabular_ir=ir,
        optimizer_plan=optimizer,
    )
    assert report["valid"] is False
    assert "unguarded_high_cardinality_merge" in {item["code"] for item in report["issues"]}


def test_plan_guard_allows_fail_fast_cardinality_validation(tmp_path: Path) -> None:
    ir, optimizer = _optimizer_fixture()
    join = ir["nodes"][0]["parameters"]["join"]
    join["public_key_pair"] = []
    join["public_left_keys"] = []
    join["public_right_keys"] = []
    join["key_mode"] = "unresolved"
    script = tmp_path / "solution.py"
    script.write_text(
        "import pandas as pd\n"
        "left = pd.read_csv('input1.csv')\n"
        "right = pd.read_csv('input2.csv')\n"
        "out = left.merge(right, on='region', how='inner', validate='many_to_one')\n"
        "out.to_csv('gt.csv', index=False)\n",
        encoding="utf-8",
    )
    report = review_plan_conformance(
        script_path=script,
        operation_plan=[{"node_id": "rule_1", "operation": "join"}],
        tabular_ir=ir,
        optimizer_plan=optimizer,
    )
    assert report["valid"] is True
    assert "high_risk_merge_protected_by_validate" in {item["code"] for item in report["advisories"]}


def test_plan_guard_does_not_apply_rejected_raw_candidate_to_derived_merge(tmp_path: Path) -> None:
    task = """Processing rules:
Rule 1: Group input1 by key and calculate total value.
Rule 2: Group input2 by key and calculate total value.
Rule 3: Merge the result of rule 1 with the result of rule 2 on key.
Output file: gt.csv.
"""
    ir = {
        "nodes": [
            {"node_id": "rule_1", "primary_operation": "aggregate", "dependencies": ["input1"]},
            {"node_id": "rule_2", "primary_operation": "aggregate", "dependencies": ["input2"]},
            {"node_id": "rule_3", "primary_operation": "join", "dependencies": ["rule_1", "rule_2"]},
        ]
    }
    optimizer = {
        "logical_plan": [
            {
                "node_id": "rule_3",
                "join_candidates": [],
                "rejected_join_candidates": [
                    {
                        "left_input": "input1",
                        "right_input": "input2",
                        "left_column": "key",
                        "right_column": "key",
                        "risk": {"level": "high", "estimated_rows": 1000000},
                        "rejection_reasons": ["rejected_input_pair_conflicts_with_public_rule"],
                    }
                ],
            }
        ]
    }
    script = tmp_path / "solution.py"
    script.write_text(
        "import pandas as pd\n"
        "input1 = pd.read_csv('input1.csv')\n"
        "input2 = pd.read_csv('input2.csv')\n"
        "rule_1 = input1.groupby('key', as_index=False)['value'].sum()\n"
        "rule_2 = input2.groupby('key', as_index=False)['value'].sum()\n"
        "out = rule_1.merge(rule_2, on='key', how='inner')\n"
        "out.to_csv('gt.csv', index=False)\n",
        encoding="utf-8",
    )
    report = review_plan_conformance(
        script_path=script,
        operation_plan=[
            {"node_id": "rule_1", "operation": "aggregate"},
            {"node_id": "rule_2", "operation": "aggregate"},
            {"node_id": "rule_3", "operation": "join"},
        ],
        tabular_ir=ir,
        optimizer_plan=optimizer,
    )
    assert report["valid"] is True
    assert "derived_merge_not_bound_to_rejected_raw_candidate" in {
        item["code"] for item in report["advisories"]
    }


def test_plan_guard_still_blocks_direct_raw_merge_for_rejected_candidate(tmp_path: Path) -> None:
    ir = {"nodes": [{"node_id": "rule_1", "primary_operation": "join", "dependencies": ["input1", "input2"]}]}
    optimizer = {
        "logical_plan": [
            {
                "node_id": "rule_1",
                "join_candidates": [],
                "rejected_join_candidates": [
                    {
                        "left_input": "input1",
                        "right_input": "input2",
                        "left_column": "key",
                        "right_column": "key",
                        "risk": {"level": "high", "estimated_rows": 1000000},
                        "rejection_reasons": ["rejected_input_pair_conflicts_with_public_rule"],
                    }
                ],
            }
        ]
    }
    script = tmp_path / "solution.py"
    script.write_text(
        "import pandas as pd\n"
        "input1 = pd.read_csv('input1.csv')\n"
        "input2 = pd.read_csv('input2.csv')\n"
        "out = input1.merge(input2, on='key', how='inner')\n"
        "out.to_csv('gt.csv', index=False)\n",
        encoding="utf-8",
    )
    report = review_plan_conformance(
        script_path=script,
        operation_plan=[{"node_id": "rule_1", "operation": "join"}],
        tabular_ir=ir,
        optimizer_plan=optimizer,
    )
    assert report["valid"] is False
    assert "unguarded_high_cardinality_merge" in {item["code"] for item in report["issues"]}


def test_plan_guard_prefers_selected_public_binding_over_same_pair_rejected_elsewhere(tmp_path: Path) -> None:
    candidate = {
        "left_input": "input1",
        "right_input": "input2",
        "left_column": "name",
        "right_column": "storm_name",
        "selection_reasons": ["exact_public_key_pair"],
        "risk": {"level": "high", "estimated_rows": 2_700_000},
    }
    rejected = dict(candidate)
    rejected.pop("selection_reasons")
    rejected["rejection_reasons"] = ["rejected_input_pair_conflicts_with_public_rule"]
    optimizer = {
        "logical_plan": [
            {"rejected_join_candidates": [rejected]},
            {"join_candidates": [candidate]},
        ]
    }
    script = tmp_path / "solution.py"
    script.write_text(
        "import pandas as pd\n"
        "left = pd.read_csv('input1.csv')\n"
        "right = pd.read_csv('input2.csv')\n"
        "out = left.merge(right, left_on='name', right_on='storm_name', how='left')\n"
        "out.to_csv('gt.csv', index=False)\n",
        encoding="utf-8",
    )
    report = review_plan_conformance(
        script_path=script,
        operation_plan=[{"node_id": "rule_1", "operation": "join"}],
        tabular_ir={"nodes": [{"primary_operation": "join"}]},
        optimizer_plan=optimizer,
    )
    assert report["valid"] is True
    assert "high_cardinality_exact_public_join" in {item["code"] for item in report["advisories"]}


def test_plan_guard_rejects_cost_driven_rebinding_of_explicit_public_keys(tmp_path: Path) -> None:
    task = """Processing rules:
Rule 1: Merge input1 and input2 based on the storm_name and name columns, retain all rows from input1.
Output file: gt.csv.
"""
    profile = {
        "inputs": [
            {"path": "input1.csv", "columns": ["name", "rownames"]},
            {"path": "input2.csv", "columns": ["storm_name", "measurement_id"]},
        ]
    }
    ir = build_tabular_ir(
        task_objective=task,
        workspace_manifest=[
            {"input_index": 1, "local_name": "input1.csv", "suffix": ".csv"},
            {"input_index": 2, "local_name": "input2.csv", "suffix": ".csv"},
        ],
        data_profiling=profile,
    )
    script = tmp_path / "solution.py"
    script.write_text(
        "import pandas as pd\n"
        "left = pd.read_csv('input1.csv')\n"
        "right = pd.read_csv('input2.csv')\n"
        "out = left.merge(right, left_on='rownames', right_on='measurement_id', how='left')\n"
        "out.to_csv('gt.csv', index=False)\n",
        encoding="utf-8",
    )
    report = review_plan_conformance(
        script_path=script,
        operation_plan=[{"node_id": "rule_1", "operation": "join"}],
        tabular_ir=ir,
        optimizer_plan={"logical_plan": []},
    )
    assert report["valid"] is False
    issue = next(item for item in report["issues"] if item["code"] == "script_join_keys_violate_public_ir")
    assert issue["node_id"] == "rule_1"
    assert issue["expected_public_keys"] == ["storm_name", "name"]


def test_ir_distinguishes_vertical_and_horizontal_concat_from_aggregation_words() -> None:
    task = """Processing rules:
Rule 1: Vertically concatenate input1 and input2 by caseid column, keeping all columns.
Rule 2: Apply min-max normalization to the weight column in input3.
Rule 3: Horizontally concatenate the result of rule 1 with input4, generating columns id, count, avg_weight.
Output file: gt.csv.
"""
    ir = build_tabular_ir(
        task_objective=task,
        workspace_manifest=[
            {"input_index": index, "local_name": f"input{index}.csv", "suffix": ".csv"}
            for index in range(1, 5)
        ],
        data_profiling={"inputs": []},
    )
    assert [node["primary_operation"] for node in ir["nodes"]] == ["append", "map_values", "concat_columns"]
    assert ir["nodes"][2]["cardinality_expectation"] == "max_input_rows_without_cartesian_expansion"


def test_plan_guard_rejects_dummy_key_cross_join_for_horizontal_concat(tmp_path: Path) -> None:
    task = """Processing rules:
Rule 1: Horizontally concatenate input1 and input2 by column order.
Output file: gt.csv.
"""
    ir = build_tabular_ir(
        task_objective=task,
        workspace_manifest=[
            {"input_index": 1, "local_name": "input1.csv", "suffix": ".csv"},
            {"input_index": 2, "local_name": "input2.csv", "suffix": ".csv"},
        ],
        data_profiling={"inputs": []},
    )
    script = tmp_path / "solution.py"
    script.write_text(
        "import pandas as pd\n"
        "left = pd.read_csv('input1.csv')\n"
        "right = pd.read_csv('input2.csv')\n"
        "# Rule 1: horizontal concat\n"
        "left['_tmp_key'] = 1\n"
        "right['_tmp_key'] = 1\n"
        "out = left.merge(right, on='_tmp_key').drop(columns=['_tmp_key'])\n"
        "out.to_csv('gt.csv', index=False)\n",
        encoding="utf-8",
    )
    report = review_plan_conformance(
        script_path=script,
        operation_plan=[{"node_id": "rule_1", "operation": "concat_columns"}],
        tabular_ir=ir,
        optimizer_plan={"logical_plan": []},
    )
    assert report["valid"] is False
    assert "script_missing_critical_ir_operator" in {item["code"] for item in report["issues"]}


def test_execution_router_keeps_simple_single_table_work_in_pandas() -> None:
    ir = {
        "schema_version": "dataflow.sdk_tabular_ir.v1",
        "numbered_rules": True,
        "nodes": [
            {
                "node_id": "rule_1",
                "source_rule": 1,
                "source_text": "Create total from quantity and price.",
                "primary_operation": "derive",
                "operations": ["derive"],
                "dependencies": [],
                "input_tables": ["input1"],
                "columns_read": ["quantity", "price"],
                "columns_created": ["total"],
                "columns_removed": [],
                "rowset_semantics": "row_preserving",
                "grain_after": "inherited",
                "can_reorder": False,
            }
        ],
    }
    profile = {
        "inputs": [
            {
                "path": "input1.csv",
                "shape": [100, 3],
                "columns": ["quantity", "price", "total"],
                "memory_usage_bytes": 2400,
            }
        ]
    }
    optimizer = build_tabular_optimizer_plan(
        task_objective="Create total from quantity and price.",
        data_profiling=profile,
        tabular_ir=ir,
    )
    route = optimizer["execution_route"]
    assert route["mode"] == "direct_in_memory"
    assert route["node_routes"][0]["engine"] == "pandas"
    assert optimizer["logical_plan"][0]["physical_plan"]["engine"] == "pandas"


def test_execution_router_uses_duckdb_for_multi_join_pipeline() -> None:
    nodes = []
    relationships = []
    for index, (left_input, right_input) in enumerate((("input1", "input2"), ("input2", "input3")), start=1):
        nodes.append(
            {
                "node_id": f"rule_{index}",
                "source_rule": index,
                "source_text": f"Join {left_input} and {right_input} on id.",
                "primary_operation": "join",
                "operations": ["join"],
                "dependencies": [] if index == 1 else ["rule_1"],
                "input_tables": [left_input, right_input],
                "columns_read": ["id"],
                "columns_created": [],
                "columns_removed": [],
                "rowset_semantics": "matched_or_unspecified_join_rows",
                "grain_after": "join_grain",
                "can_reorder": False,
                "parameters": {"join": {"public_key_pair": ["id", "id"]}},
            }
        )
        relationships.append(
            {
                "left_input": left_input,
                "right_input": right_input,
                "left_column": "id",
                "right_column": "id",
                "left_overlap_coverage": 1.0,
                "right_overlap_coverage": 1.0,
                "left_rows": 10000,
                "right_rows": 10000,
                "left_distinct": 10000,
                "right_distinct": 10000,
                "left_unique": True,
                "right_unique": True,
                "estimated_inner_rows": 10000,
                "estimated_materialized_bytes_lower_bound": 1_000_000,
                "many_to_many": False,
            }
        )
    ir = {"schema_version": "dataflow.sdk_tabular_ir.v1", "numbered_rules": True, "nodes": nodes}
    profile = {
        "inputs": [
            {"path": f"input{index}.csv", "shape": [10000, 3], "columns": ["id", "value"], "memory_usage_bytes": 240000}
            for index in range(1, 4)
        ],
        "cross_table_relationships": relationships,
    }
    optimizer = build_tabular_optimizer_plan(
        task_objective="Join three inputs through the public id key.",
        data_profiling=profile,
        tabular_ir=ir,
    )
    route = optimizer["execution_route"]
    assert route["mode"] == "duckdb_relational"
    assert {item["engine"] for item in route["node_routes"]} == {"duckdb_sql"}
    assert all(node["physical_plan"]["engine"] == "duckdb_sql" for node in optimizer["logical_plan"])
    assert all("duckdb_sql" in node["physical_plan"]["implementation"] for node in optimizer["logical_plan"])


def test_execution_router_makes_high_risk_duckdb_join_mandatory() -> None:
    ir = {
        "schema_version": "dataflow.sdk_tabular_ir.v1",
        "numbered_rules": True,
        "nodes": [
            {
                "node_id": "rule_1",
                "source_rule": 1,
                "source_text": "Join input1 and input2 on id.",
                "primary_operation": "join",
                "operations": ["join"],
                "dependencies": [],
                "input_tables": ["input1", "input2"],
                "columns_read": ["id"],
                "columns_created": [],
                "columns_removed": [],
                "rowset_semantics": "matched_or_unspecified_join_rows",
                "grain_after": "join_grain",
                "can_reorder": False,
                "parameters": {"join": {"public_key_pair": ["id", "id"]}},
            }
        ],
    }
    profile = {
        "inputs": [
            {"path": "input1.csv", "shape": [200000, 3], "columns": ["id", "value"], "memory_usage_bytes": 8_000_000},
            {"path": "input2.csv", "shape": [200000, 3], "columns": ["id", "label"], "memory_usage_bytes": 8_000_000},
        ],
        "cross_table_relationships": [
            {
                "left_input": "input1",
                "right_input": "input2",
                "left_column": "id",
                "right_column": "id",
                "left_overlap_coverage": 1.0,
                "right_overlap_coverage": 1.0,
                "left_rows": 200000,
                "right_rows": 200000,
                "left_distinct": 50000,
                "right_distinct": 50000,
                "left_unique": False,
                "right_unique": False,
                "estimated_inner_rows": 800000,
                "estimated_materialized_bytes_lower_bound": 96_000_000,
                "many_to_many": True,
            }
        ],
    }
    optimizer = build_tabular_optimizer_plan(
        task_objective="Join input1 and input2 on id.",
        data_profiling=profile,
        tabular_ir=ir,
    )
    route = optimizer["execution_route"]["node_routes"][0]
    assert route["risk"] == "high"
    assert route["engine"] == "duckdb_sql"
    assert route["mandatory"] is True


def test_ir_compiles_public_category_boundaries() -> None:
    task = (
        "Rule 1: Add a new column budget_level, categorized by budget field: "
        "less than 15 as 'Low', 15 to 50 as 'Medium', greater than 50 as 'High'."
    )
    profile = {"inputs": [{"path": "input1.csv", "columns": ["budget"]}]}
    ir = build_tabular_ir(
        task_objective=task,
        workspace_manifest=[{"input_index": 1, "local_name": "input1.csv", "suffix": ".csv"}],
        data_profiling=profile,
    )
    bucket = ir["nodes"][0]["parameters"]["bucketize"]
    assert bucket["source_column"] == "budget"
    assert bucket["output_column"] == "budget_level"
    medium = next(item for item in bucket["intervals"] if item["label"] == "Medium")
    assert medium["lower_inclusive"] is True
    assert medium["upper_inclusive"] is True


def test_execution_router_preserves_workbook_native_edits() -> None:
    ir = {
        "schema_version": "dataflow.sdk_tabular_ir.v1",
        "numbered_rules": False,
        "nodes": [
            {
                "node_id": "op_1",
                "source_text": "Fill formulas in the target workbook range.",
                "primary_operation": "workbook_edit",
                "operations": ["workbook_edit"],
                "dependencies": [],
                "input_tables": ["input1"],
                "columns_read": [],
                "columns_created": [],
                "columns_removed": [],
                "rowset_semantics": "workbook_structure_preserving",
                "grain_after": "cell_range",
                "can_reorder": False,
            }
        ],
    }
    optimizer = build_tabular_optimizer_plan(
        task_objective="Fill formulas in the target workbook range.",
        data_profiling={"inputs": [{"path": "input1.xlsx", "shape": [200, 12]}]},
        tabular_ir=ir,
    )
    route = optimizer["execution_route"]
    assert route["mode"] == "workbook_native"
    assert route["node_routes"][0]["engine"] == "openpyxl"


def test_plan_guard_understands_duckdb_sql_join_keys(tmp_path: Path) -> None:
    task = "Rule 1: Merge input1 and input2 based on customer_id and client_id columns."
    profile = {
        "inputs": [
            {"path": "input1.csv", "columns": ["customer_id", "amount"]},
            {"path": "input2.csv", "columns": ["client_id", "label"]},
        ]
    }
    ir = build_tabular_ir(
        task_objective=task,
        workspace_manifest=[
            {"input_index": 1, "local_name": "input1.csv", "suffix": ".csv"},
            {"input_index": 2, "local_name": "input2.csv", "suffix": ".csv"},
        ],
        data_profiling=profile,
    )
    script = tmp_path / "solution.py"
    script.write_text(
        "import duckdb\n"
        "import os\n"
        "con = duckdb.connect()\n"
        "con.execute(\"CREATE VIEW left_table AS SELECT * FROM read_csv_auto('input1.csv')\")\n"
        "con.execute(\"CREATE VIEW right_table AS SELECT * FROM read_csv_auto('input2.csv')\")\n"
        "# Rule 1: public join\n"
        "result = con.execute(\"\"\"\n"
        "SELECT l.*, r.label FROM left_table AS l\n"
        "INNER JOIN right_table AS r ON l.customer_id = r.client_id\n"
        "\"\"\").df()\n"
        "result.to_csv('gt.csv', index=False)\n",
        encoding="utf-8",
    )
    optimizer = {
        "logical_plan": [],
        "execution_route": {
            "node_routes": [
                {"node_id": "rule_1", "engine": "duckdb_sql", "mandatory": False}
            ]
        },
    }
    report = review_plan_conformance(
        script_path=script,
        operation_plan=[{"node_id": "rule_1", "operation": "join", "physical_implementation": "duckdb_sql"}],
        tabular_ir=ir,
        optimizer_plan=optimizer,
    )
    assert report["valid"] is True
    assert any(item.get("engine") == "duckdb_sql" for item in report["observed_merges"])
    assert "duckdb_execution_route_lowered" in {item["code"] for item in report["advisories"]}


def test_ir_distinguishes_group_ordering_from_reducing_aggregation() -> None:
    task = """Processing rules:
Rule 1: Group input1 by league, retain all columns, arrange groups alphabetically.
Rule 2: Group the result of rule 1 by team and sort each group by salary ascending.
Rule 3: Group the result of rule 2 by league and calculate the sum of sales as total_sales.
Rule 4: Swap the positions of the 5th column and the 8th column.
"""
    profile = {
        "inputs": [
            {"path": "input1.csv", "columns": ["league", "team", "salary", "sales"]}
        ]
    }
    ir = build_tabular_ir(
        task_objective=task,
        workspace_manifest=[{"input_index": 1, "local_name": "input1.csv", "suffix": ".csv"}],
        data_profiling=profile,
    )
    assert [node["primary_operation"] for node in ir["nodes"]] == [
        "sort",
        "sort",
        "aggregate",
        "reorder_columns",
    ]
    assert ir["nodes"][0]["parameters"]["sort"]["grouping_without_reduction"] is True
    assert ir["nodes"][2]["grain_after"] == "group_or_pivot_grain"
    assert ir["nodes"][3]["parameters"]["positional"]["implementation_positions_0_based"] == [4, 7]


def test_schema_plan_keeps_local_split_source_but_projects_only_named_side_payload() -> None:
    task = """Processing rules:
Rule 1: Split the Count column in input1 into two columns BallCount and StrikeCount, keeping all other original columns.
Rule 2: Split the DateTime column in input2 into two columns Date and Time, keeping all other original columns.
Rule 3: Based on the result of rule 1 and the result of rule 2, inner join on id and add Date and Time columns to the result of rule 1.
Rule 4: Output all columns.
"""
    profile = {
        "inputs": [
            {"path": "input1.csv", "input_name": "input1", "columns": ["id", "Count", "value"]},
            {"path": "input2.csv", "input_name": "input2", "columns": ["id", "DateTime"]},
        ]
    }
    ir = build_tabular_ir(
        task_objective=task,
        workspace_manifest=[
            {"input_index": 1, "local_name": "input1.csv", "suffix": ".csv"},
            {"input_index": 2, "local_name": "input2.csv", "suffix": ".csv"},
        ],
        data_profiling=profile,
    )
    schema = build_schema_plan(data_profiling=profile, tabular_ir=ir)
    rule_2 = schema["node_contracts"][1]
    rule_3 = schema["node_contracts"][2]
    assert rule_2["ordered_schema_after"] == ["id", "DateTime", "Date", "Time"]
    assert rule_3["join_payload_columns"] == ["Date", "Time"]
    assert schema["final_expected_schema"] == [
        "id",
        "Count",
        "value",
        "BallCount",
        "StrikeCount",
        "Date",
        "Time",
    ]


def test_intermediate_join_does_not_rebind_to_unrelated_raw_profile_candidate() -> None:
    task = """Processing rules:
Rule 1: Merge input1 and input2 based on id column.
Rule 2: Merge the result of rule 1 with input3 based on id column using a left join.
"""
    profile = {
        "inputs": [
            {"path": f"input{index}.csv", "input_name": f"input{index}", "columns": ["id", f"v{index}"]}
            for index in range(1, 4)
        ],
        "cross_table_relationships": [
            {
                "left_input": "input1",
                "right_input": "input2",
                "left_column": "id",
                "right_column": "id",
                "left_overlap_coverage": 1.0,
                "right_overlap_coverage": 1.0,
                "left_rows": 10,
                "right_rows": 10,
                "left_distinct": 10,
                "right_distinct": 10,
                "left_unique": True,
                "right_unique": True,
                "estimated_inner_rows": 10,
                "many_to_many": False,
            }
        ],
    }
    ir = build_tabular_ir(
        task_objective=task,
        workspace_manifest=[
            {"input_index": index, "local_name": f"input{index}.csv", "suffix": ".csv"}
            for index in range(1, 4)
        ],
        data_profiling=profile,
    )
    optimizer = build_tabular_optimizer_plan(task_objective=task, data_profiling=profile, tabular_ir=ir)
    second = optimizer["logical_plan"][1]
    assert second.get("selected_public_binding") is None
    assert second["physical_plan"]["left_keys"] == ["id"]
    assert second["physical_plan"]["right_keys"] == ["id"]
    assert second["physical_plan"]["status"] == "planned"


def test_entity_resolution_integration_is_full_outer_public_contract() -> None:
    task = (
        "Rule 1: Identify and merge records in input1 and input2 pointing to the same entity, "
        "tolerating spelling differences, retain all columns and remove duplicate records after merging."
    )
    profile = {
        "inputs": [
            {"path": "input1.csv", "columns": ["id", "name"]},
            {"path": "input2.csv", "columns": ["id", "name"]},
        ]
    }
    ir = build_tabular_ir(
        task_objective=task,
        workspace_manifest=[
            {"input_index": 1, "local_name": "input1.csv", "suffix": ".csv"},
            {"input_index": 2, "local_name": "input2.csv", "suffix": ".csv"},
        ],
        data_profiling=profile,
    )
    join = ir["nodes"][0]["parameters"]["join"]
    assert join["entity_resolution_mode"] == "integrated_union"
    assert join["row_retention"] == "full_outer"
    assert ir["nodes"][0]["rowset_semantics"] == "all_entities_from_both_inputs_with_match_coalescing"


def test_entity_resolution_plan_uses_shared_public_normalization_helpers() -> None:
    task = (
        "Rule 1: Identify and merge input1 and input2 records pointing to the same entity, "
        "tolerating format differences in names and spelling variations in city names, "
        "retain all columns and remove duplicate records after merging."
    )
    profile = {
        "inputs": [
            {
                "path": "input1.csv",
                "columns": ["id", "name", "city", "id_str", "name_clean", "city_clean"],
            },
            {
                "path": "input2.csv",
                "columns": ["id", "name", "city", "id_str", "name_clean", "city_clean"],
            },
        ]
    }
    ir = build_tabular_ir(
        task_objective=task,
        workspace_manifest=[
            {"input_index": 1, "local_name": "input1.csv", "suffix": ".csv"},
            {"input_index": 2, "local_name": "input2.csv", "suffix": ".csv"},
        ],
        data_profiling=profile,
    )
    optimizer = build_tabular_optimizer_plan(
        task_objective=task,
        data_profiling=profile,
        tabular_ir=ir,
    )
    physical = optimizer["logical_plan"][0]["physical_plan"]
    contract = physical["entity_resolution_contract"]
    assert physical["join_type"] == "outer"
    assert physical["left_keys"] == ["id_str", "name_clean", "city_clean"]
    assert physical["right_keys"] == ["id_str", "name_clean", "city_clean"]
    assert contract["preserve_unmatched_entities"] is True
    assert contract["preserve_unmatched_left"] is True
    assert contract["prohibit_unconstrained_fuzzy_cartesian_join"] is True
    assert optimizer["execution_route"]["node_routes"][0]["physical_implementation"].startswith(
        "duckdb_sql_staged_entity_resolution"
    )


def test_plan_guard_accepts_single_source_normalized_public_key_helper(tmp_path: Path) -> None:
    task = (
        "Rule 1: Merge input1 and input2 by full_name using case-insensitive comparison and trimmed whitespace."
    )
    profile = {
        "inputs": [
            {"path": "input1.csv", "columns": ["full_name", "value"]},
            {"path": "input2.csv", "columns": ["full_name", "label"]},
        ]
    }
    ir = build_tabular_ir(
        task_objective=task,
        workspace_manifest=[
            {"input_index": 1, "local_name": "input1.csv", "suffix": ".csv"},
            {"input_index": 2, "local_name": "input2.csv", "suffix": ".csv"},
        ],
        data_profiling=profile,
    )
    script = tmp_path / "solution.py"
    script.write_text(
        "import pandas as pd\n"
        "left = pd.read_csv('input1.csv')\n"
        "right = pd.read_csv('input2.csv')\n"
        "left['_name_key'] = left['full_name'].str.strip().str.casefold()\n"
        "right['_name_key'] = right['full_name'].str.strip().str.casefold()\n"
        "out = left.merge(right, on='_name_key', how='inner')\n"
        "out.to_csv('gt.csv', index=False)\n",
        encoding="utf-8",
    )
    report = review_plan_conformance(
        script_path=script,
        operation_plan=[{"node_id": "rule_1", "operation": "join"}],
        tabular_ir=ir,
        optimizer_plan={"logical_plan": []},
    )
    assert report["valid"] is True
    assert "script_join_keys_violate_public_ir" not in {item["code"] for item in report["issues"]}


def test_entity_resolution_keeps_public_left_retention_orthogonal_to_matching() -> None:
    task = (
        "Rule 1: Identify and merge records pointing to the same person in input1 and input2, matching by "
        "full_name field with case-insensitive comparison and trimmed whitespace, retain all rows from input1."
    )
    profile = {
        "inputs": [
            {"path": "input1.csv", "columns": ["full_name", "value"]},
            {"path": "input2.csv", "columns": ["full_name", "label"]},
        ]
    }
    ir = build_tabular_ir(
        task_objective=task,
        workspace_manifest=[
            {"input_index": 1, "local_name": "input1.csv", "suffix": ".csv"},
            {"input_index": 2, "local_name": "input2.csv", "suffix": ".csv"},
        ],
        data_profiling=profile,
    )
    optimizer = build_tabular_optimizer_plan(task_objective=task, data_profiling=profile, tabular_ir=ir)
    physical = optimizer["logical_plan"][0]["physical_plan"]
    assert physical["left_keys"] == ["full_name"]
    assert physical["join_type"] == "left"
    assert physical["entity_resolution_contract"]["preserve_unmatched_left"] is True
    assert physical["entity_resolution_contract"]["public_normalization"] == {
        "casefold": True,
        "trim_whitespace": True,
        "keep_source_payload_unchanged": True,
    }


def test_ir_infers_left_retention_for_schema_enrichment() -> None:
    task = (
        "Rule 1: Merge the current result with input2 based on customer_id, retain all columns from the "
        "current result and the risk_score column from input2."
    )
    profile = {
        "inputs": [
            {"path": "input1.csv", "columns": ["customer_id", "amount"]},
            {"path": "input2.csv", "columns": ["customer_id", "risk_score"]},
        ]
    }
    ir = build_tabular_ir(
        task_objective=task,
        workspace_manifest=[
            {"input_index": 1, "local_name": "input1.csv", "suffix": ".csv"},
            {"input_index": 2, "local_name": "input2.csv", "suffix": ".csv"},
        ],
        data_profiling=profile,
    )
    join = ir["nodes"][0]["parameters"]["join"]
    assert join["row_retention"] == "left"
    assert join["retain_all_columns"] is True


def test_ir_recognizes_retaining_all_columns_gerund() -> None:
    task = "Rule 1: Merge input1 and input2 on id, retaining all columns."
    profile = {
        "inputs": [
            {"path": "input1.csv", "columns": ["id", "name"]},
            {"path": "input2.csv", "columns": ["id", "name"]},
        ]
    }
    ir = build_tabular_ir(
        task_objective=task,
        workspace_manifest=[
            {"input_index": 1, "local_name": "input1.csv", "suffix": ".csv"},
            {"input_index": 2, "local_name": "input2.csv", "suffix": ".csv"},
        ],
        data_profiling=profile,
    )
    assert ir["nodes"][0]["parameters"]["join"]["retain_all_columns"] is True
    schema = build_schema_plan(data_profiling=profile, tabular_ir=ir)
    assert schema["node_contracts"][0]["column_collision_policy"] == "preserve_both_with_deterministic_suffixes"


def test_schema_plan_ranks_overlapping_sources_from_public_quality() -> None:
    task = "Rule 1: Merge input1 and input2 on id, retaining all columns."
    profile = {
        "inputs": [
            {
                "input_index": 1,
                "input_name": "input1",
                "columns": ["id", "name"],
                "column_profiles": [
                    {"name": "id", "row_count": 100, "non_null_count": 100},
                    {
                        "name": "name",
                        "row_count": 100,
                        "non_null_count": 100,
                        "blank_string_count": 0,
                        "string_summary": {"trim_changed_count": 0, "casefold_collision_count": 0},
                    },
                ],
            },
            {
                "input_index": 2,
                "input_name": "input2",
                "columns": ["id", "name"],
                "column_profiles": [
                    {"name": "id", "row_count": 100, "non_null_count": 100},
                    {
                        "name": "name",
                        "row_count": 100,
                        "non_null_count": 95,
                        "blank_string_count": 3,
                        "string_summary": {"trim_changed_count": 7, "casefold_collision_count": 4},
                    },
                ],
            },
        ]
    }
    ir = build_tabular_ir(
        task_objective=task,
        workspace_manifest=[
            {"input_index": 1, "local_name": "input1.csv", "suffix": ".csv"},
            {"input_index": 2, "local_name": "input2.csv", "suffix": ".csv"},
        ],
        data_profiling=profile,
    )
    schema = build_schema_plan(data_profiling=profile, tabular_ir=ir)
    overlap = schema["node_contracts"][0]["overlap_resolution_contract"]
    name_binding = next(item for item in overlap["bindings"] if item["semantic_column"] == "name")
    assert name_binding["recommended_canonical_source"] == {"input": "input1", "column": "name"}
    assert overlap["prohibit_silent_left_bias"] is True


def test_schema_plan_explicit_replacement_overrides_profile_ranking() -> None:
    task = """Processing rules:
Rule 1: Use input1 and retain id and state columns.
Rule 2: Use input2 and retain id and state columns.
Rule 3: Merge the result of rule 1 with the result of rule 2 based on id; the state column from rule 2 replaces the corresponding column in rule 1.
"""
    profile = {
        "inputs": [
            {
                "input_index": 1,
                "input_name": "input1",
                "columns": ["id", "state"],
                "column_profiles": [
                    {"name": "id", "row_count": 100, "non_null_count": 100},
                    {"name": "state", "row_count": 100, "non_null_count": 100},
                ],
            },
            {
                "input_index": 2,
                "input_name": "input2",
                "columns": ["id", "state"],
                "column_profiles": [
                    {"name": "id", "row_count": 80, "non_null_count": 80},
                    {"name": "state", "row_count": 80, "non_null_count": 70},
                ],
            },
        ]
    }
    ir = build_tabular_ir(
        task_objective=task,
        workspace_manifest=[
            {"input_index": 1, "local_name": "input1.csv", "suffix": ".csv"},
            {"input_index": 2, "local_name": "input2.csv", "suffix": ".csv"},
        ],
        data_profiling=profile,
    )
    schema = build_schema_plan(data_profiling=profile, tabular_ir=ir)
    contract = next(item for item in schema["node_contracts"] if item["node_id"] == "rule_3")
    state_binding = next(
        item
        for item in contract["overlap_resolution_contract"]["bindings"]
        if item["semantic_column"] == "state"
    )
    assert state_binding["recommended_canonical_source"] == {"input": "input2", "column": "state"}
    assert state_binding["selection_basis"] == "explicit public replacement source"


def test_plan_guard_rejects_projection_of_profiled_canonical_overlap_source(tmp_path: Path) -> None:
    task = "Rule 1: Merge input1 and input2 on id, retaining all columns."
    profile = {
        "inputs": [
            {
                "input_index": 1,
                "input_name": "input1",
                "columns": ["id", "name"],
                "column_profiles": [
                    {"name": "id", "row_count": 100, "non_null_count": 100},
                    {"name": "name", "row_count": 100, "non_null_count": 100},
                ],
            },
            {
                "input_index": 2,
                "input_name": "input2",
                "columns": ["id", "name"],
                "column_profiles": [
                    {"name": "id", "row_count": 80, "non_null_count": 80},
                    {"name": "name", "row_count": 80, "non_null_count": 70},
                ],
            },
        ]
    }
    ir = build_tabular_ir(
        task_objective=task,
        workspace_manifest=[
            {"input_index": 1, "local_name": "input1.csv", "suffix": ".csv"},
            {"input_index": 2, "local_name": "input2.csv", "suffix": ".csv"},
        ],
        data_profiling=profile,
    )
    optimizer = build_tabular_optimizer_plan(task_objective=task, data_profiling=profile, tabular_ir=ir)
    script = tmp_path / "bad_overlap.py"
    script.write_text(
        "import pandas as pd\n"
        "input1 = pd.read_csv('input1.csv')\n"
        "input2 = pd.read_csv('input2.csv')\n"
        "out = input2.merge(input1[['id']], on='id', how='inner')\n"
        "out.to_csv('gt.csv', index=False)\n",
        encoding="utf-8",
    )
    report = review_plan_conformance(
        script_path=script,
        operation_plan=[{"node_id": "rule_1", "operation": "join"}],
        tabular_ir=ir,
        optimizer_plan=optimizer,
    )
    assert report["valid"] is False
    issue = next(item for item in report["issues"] if item["code"] == "canonical_overlap_source_projected_away")
    assert issue["sites"][0]["semantic_column"] == "name"


def test_plan_guard_requires_profiled_canonical_suffix_binding(tmp_path: Path) -> None:
    task = "Rule 1: Merge input1 and input2 on id, retaining all columns."
    profile = {
        "inputs": [
            {
                "input_index": 1,
                "input_name": "input1",
                "columns": ["id", "name"],
                "column_profiles": [
                    {"name": "id", "row_count": 80, "non_null_count": 80},
                    {"name": "name", "row_count": 80, "non_null_count": 70},
                ],
            },
            {
                "input_index": 2,
                "input_name": "input2",
                "columns": ["id", "name"],
                "column_profiles": [
                    {"name": "id", "row_count": 100, "non_null_count": 100},
                    {"name": "name", "row_count": 100, "non_null_count": 100},
                ],
            },
        ]
    }
    ir = build_tabular_ir(
        task_objective=task,
        workspace_manifest=[
            {"input_index": 1, "local_name": "input1.csv", "suffix": ".csv"},
            {"input_index": 2, "local_name": "input2.csv", "suffix": ".csv"},
        ],
        data_profiling=profile,
    )
    optimizer = build_tabular_optimizer_plan(task_objective=task, data_profiling=profile, tabular_ir=ir)
    bad_script = tmp_path / "bad_binding.py"
    bad_script.write_text(
        "import pandas as pd\n"
        "input1 = pd.read_csv('input1.csv')\n"
        "input2 = pd.read_csv('input2.csv')\n"
        "out = input1.merge(input2, on='id', how='inner', suffixes=('', '_right'))\n"
        "out.to_csv('gt.csv', index=False)\n",
        encoding="utf-8",
    )
    bad_report = review_plan_conformance(
        script_path=bad_script,
        operation_plan=[{"node_id": "rule_1", "operation": "join"}],
        tabular_ir=ir,
        optimizer_plan=optimizer,
    )
    issue = next(item for item in bad_report["issues"] if item["code"] == "canonical_overlap_source_not_bound")
    assert issue["sites"][0]["expected_merged_column"] == "name_right"

    good_script = tmp_path / "good_binding.py"
    good_script.write_text(
        "import pandas as pd\n"
        "input1 = pd.read_csv('input1.csv')\n"
        "input2 = pd.read_csv('input2.csv')\n"
        "out = input1.merge(input2, on='id', how='inner', suffixes=('', '_right'))\n"
        "out['name'] = out['name_right'].combine_first(out['name'])\n"
        "out.to_csv('gt.csv', index=False)\n",
        encoding="utf-8",
    )
    good_report = review_plan_conformance(
        script_path=good_script,
        operation_plan=[{"node_id": "rule_1", "operation": "join"}],
        tabular_ir=ir,
        optimizer_plan=optimizer,
    )
    assert "canonical_overlap_source_not_bound" not in {
        item["code"] for item in good_report["issues"]
    }


def test_plan_guard_enforces_profiled_entity_joint_key_contract(tmp_path: Path) -> None:
    task = (
        "Rule 1: Identify and merge input1 and input2 records pointing to the same entity, tolerating format "
        "differences in names and spelling variations in city names, retain all columns and remove duplicates."
    )
    columns = ["id", "name", "city", "id_str", "name_clean", "city_clean"]
    profile = {
        "inputs": [
            {"path": "input1.csv", "columns": columns},
            {"path": "input2.csv", "columns": columns},
        ]
    }
    ir = build_tabular_ir(
        task_objective=task,
        workspace_manifest=[
            {"input_index": 1, "local_name": "input1.csv", "suffix": ".csv"},
            {"input_index": 2, "local_name": "input2.csv", "suffix": ".csv"},
        ],
        data_profiling=profile,
    )
    optimizer = build_tabular_optimizer_plan(task_objective=task, data_profiling=profile, tabular_ir=ir)
    bad_script = tmp_path / "bad.py"
    bad_script.write_text(
        "import pandas as pd\n"
        "left = pd.read_csv('input1.csv')\n"
        "right = pd.read_csv('input2.csv')\n"
        "# Rule 1: entity resolution\n"
        "out = left.merge(right, on='id', how='outer')\n"
        "out.to_csv('gt.csv', index=False)\n",
        encoding="utf-8",
    )
    bad_report = review_plan_conformance(
        script_path=bad_script,
        operation_plan=[{"node_id": "rule_1", "operation": "join"}],
        tabular_ir=ir,
        optimizer_plan=optimizer,
    )
    assert bad_report["valid"] is False
    assert "entity_resolution_keys_violate_public_optimizer" in {
        item["code"] for item in bad_report["issues"]
    }

    good_script = tmp_path / "good.py"
    good_script.write_text(
        "import pandas as pd\n"
        "left = pd.read_csv('input1.csv')\n"
        "right = pd.read_csv('input2.csv')\n"
        "# Rule 1: entity resolution\n"
        "entity_keys = ['id_str', 'name_clean', 'city_clean']\n"
        "out = left.merge(right, on=entity_keys, how='outer')\n"
        "out.to_csv('gt.csv', index=False)\n",
        encoding="utf-8",
    )
    good_report = review_plan_conformance(
        script_path=good_script,
        operation_plan=[{"node_id": "rule_1", "operation": "join"}],
        tabular_ir=ir,
        optimizer_plan=optimizer,
    )
    assert good_report["valid"] is True
    assert "entity_resolution_joint_key_lowered" in {item["code"] for item in good_report["advisories"]}


def test_plan_guard_rejects_unrequested_cleanup_of_split_fragments(tmp_path: Path) -> None:
    task = (
        "Rule 1: Split the DateTime column in input1 by the 'T' delimiter into two columns Date and Time_new, "
        "keeping all other original columns."
    )
    profile = {"inputs": [{"path": "input1.csv", "columns": ["DateTime"]}]}
    ir = build_tabular_ir(
        task_objective=task,
        workspace_manifest=[{"input_index": 1, "local_name": "input1.csv", "suffix": ".csv"}],
        data_profiling=profile,
    )
    assert ir["nodes"][0]["parameters"]["split"]["preserve_fragment_text_exactly"] is True
    script = tmp_path / "solution.py"
    script.write_text(
        "import pandas as pd\n"
        "data = pd.read_csv('input1.csv')\n"
        "parts = data['DateTime'].str.split('T', n=1, expand=True)\n"
        "data['Date'] = parts[0]\n"
        "data['Time_new'] = parts[1].str.rstrip('Z')\n"
        "data.to_csv('gt.csv', index=False)\n",
        encoding="utf-8",
    )
    report = review_plan_conformance(
        script_path=script,
        operation_plan=[{"node_id": "rule_1", "operation": "split"}],
        tabular_ir=ir,
        optimizer_plan={"logical_plan": []},
    )
    assert report["valid"] is False
    issue = next(item for item in report["issues"] if item["code"] == "split_fragment_unrequested_postprocessing")
    assert issue["sites"][0]["column"] == "Time_new"
    assert issue["sites"][0]["methods"] == ["rstrip"]


def test_plan_guard_rejects_degenerate_minmax_denominator(tmp_path: Path) -> None:
    task = "Rule 1: Perform Min-Max normalization on amount using (x-min)/(max-min)."
    profile = {"inputs": [{"path": "input1.csv", "columns": ["amount"]}]}
    ir = build_tabular_ir(
        task_objective=task,
        workspace_manifest=[{"input_index": 1, "local_name": "input1.csv", "suffix": ".csv"}],
        data_profiling=profile,
    )

    bad_script = tmp_path / "bad_minmax.py"
    bad_script.write_text(
        "import pandas as pd\n"
        "data = pd.read_csv('input1.csv')\n"
        "minimum = data['amount'].min()\n"
        "maximum = data['amount'].max()\n"
        "data['amount'] = (data['amount'] - minimum) / (maximum - maximum)\n"
        "data.to_csv('gt.csv', index=False)\n",
        encoding="utf-8",
    )
    bad_report = review_plan_conformance(
        script_path=bad_script,
        operation_plan=[{"node_id": "rule_1", "operation": "map_values"}],
        tabular_ir=ir,
        optimizer_plan={"logical_plan": []},
    )
    assert bad_report["valid"] is False
    assert "degenerate_normalization_denominator" in {
        item["code"] for item in bad_report["issues"]
    }

    good_script = tmp_path / "good_minmax.py"
    good_script.write_text(
        "import pandas as pd\n"
        "data = pd.read_csv('input1.csv')\n"
        "minimum = data['amount'].min()\n"
        "maximum = data['amount'].max()\n"
        "data['amount'] = (data['amount'] - minimum) / (maximum - minimum)\n"
        "data.to_csv('gt.csv', index=False)\n",
        encoding="utf-8",
    )
    good_report = review_plan_conformance(
        script_path=good_script,
        operation_plan=[{"node_id": "rule_1", "operation": "map_values"}],
        tabular_ir=ir,
        optimizer_plan={"logical_plan": []},
    )
    assert good_report["valid"] is True
    assert "degenerate_normalization_denominator" not in {
        item["code"] for item in good_report["issues"]
    }


def test_plan_guard_rejects_unrequested_cleanup_inside_formatted_derivation(tmp_path: Path) -> None:
    task = (
        "Rule 1: Merge first_name and last_name into a full_name column in the format "
        "'first_name last_name'."
    )
    profile = {
        "inputs": [
            {"path": "input1.csv", "columns": ["first_name", "last_name"]},
        ]
    }
    ir = build_tabular_ir(
        task_objective=task,
        workspace_manifest=[{"input_index": 1, "local_name": "input1.csv", "suffix": ".csv"}],
        data_profiling=profile,
    )
    derive = ir["nodes"][0]["parameters"]["derive"]
    assert derive["preserve_source_fragments_exactly"] is True
    assert derive["public_format_literal"] == "first_name last_name"

    bad_script = tmp_path / "bad_derive.py"
    bad_script.write_text(
        "import pandas as pd\n"
        "data = pd.read_csv('input1.csv')\n"
        "data['full_name'] = data['first_name'].str.strip() + ' ' + data['last_name'].str.strip()\n"
        "data.to_csv('gt.csv', index=False)\n",
        encoding="utf-8",
    )
    bad_report = review_plan_conformance(
        script_path=bad_script,
        operation_plan=[{"node_id": "rule_1", "operation": "derive"}],
        tabular_ir=ir,
        optimizer_plan={"logical_plan": []},
    )
    assert bad_report["valid"] is False
    assert "derive_fragment_unrequested_preprocessing" in {
        item["code"] for item in bad_report["issues"]
    }

    good_script = tmp_path / "good_derive.py"
    good_script.write_text(
        "import pandas as pd\n"
        "data = pd.read_csv('input1.csv')\n"
        "data['full_name'] = data['first_name'] + ' ' + data['last_name']\n"
        "data['_full_name_key'] = data['full_name'].str.strip().str.casefold()\n"
        "data.to_csv('gt.csv', index=False)\n",
        encoding="utf-8",
    )
    good_report = review_plan_conformance(
        script_path=good_script,
        operation_plan=[{"node_id": "rule_1", "operation": "derive"}],
        tabular_ir=ir,
        optimizer_plan={"logical_plan": []},
    )
    assert good_report["valid"] is True


def test_schema_plan_carries_detail_branch_to_terminal_group_grain() -> None:
    task = """Processing rules:
Rule 1: Based on input1, group by league and calculate average hits as avg_hits, with results containing fields: league, avg_hits.
Rule 2: Based on the result of rule 1 and input2, merge by league using left join and add salary.
Rule 3: Based on the result of rule 2 and detail records from input1, group by league and division, sum homer as total_homers, and retain full_name and atbat as representative fields.
Rule 4: Select the following columns in this order: league, division, total_homers, avg_hits, salary, full_name, atbat.
Output file: gt.csv.
"""
    profile = {
        "inputs": [
            {
                "path": "input1.csv",
                "input_name": "input1",
                "columns": ["league", "division", "hits", "homer", "full_name", "atbat"],
            },
            {
                "path": "input2.csv",
                "input_name": "input2",
                "columns": ["league", "salary"],
            },
        ]
    }
    ir = build_tabular_ir(
        task_objective=task,
        workspace_manifest=[
            {"input_index": 1, "local_name": "input1.csv", "suffix": ".csv"},
            {"input_index": 2, "local_name": "input2.csv", "suffix": ".csv"},
        ],
        data_profiling=profile,
    )
    schema = build_schema_plan(data_profiling=profile, tabular_ir=ir)
    first_aggregate = schema["node_contracts"][0]
    terminal_aggregate = schema["node_contracts"][2]
    assert {"homer", "full_name", "atbat"}.issubset(
        set(first_aggregate["detail_branch_required"]["columns"])
    )
    assert {"full_name", "atbat"}.issubset(
        set(terminal_aggregate["representative_columns_required"]["columns"])
    )
    assert terminal_aggregate["representative_columns_required"]["must_not_expand_back_to_detail_rows"] is True
    assert terminal_aggregate["detail_branch_inputs_required"][0]["from_aggregate"] == "rule_1"


def test_schema_plan_binds_natural_projection_labels_to_public_current_columns() -> None:
    task = (
        "Rule 1: Select the following columns from input1 and output in this order: "
        "school identifier, school_location, state code, zip code, predominant degree, "
        "highest degree, control type, locale type, locale size. Output file: gt.csv."
    )
    columns = [
        "id",
        "school_id",
        "school_location",
        "state",
        "zip",
        "deg_predominant",
        "deg_highest",
        "control",
        "locale_type",
    ]
    profile = {"inputs": [{"path": "input1.csv", "input_name": "input1", "columns": columns}]}
    ir = build_tabular_ir(
        task_objective=task,
        workspace_manifest=[{"input_index": 1, "local_name": "input1.csv", "suffix": ".csv"}],
        data_profiling=profile,
    )
    schema = build_schema_plan(data_profiling=profile, tabular_ir=ir)
    contract = schema["node_contracts"][0]
    assert schema["final_expected_schema"] == [
        "id",
        "school_location",
        "state",
        "zip",
        "deg_predominant",
        "deg_highest",
        "control",
        "locale_type",
    ]
    assert contract["unresolved_projection_labels"] == ["locale size"]
    assert schema["ambiguities"][0]["kind"] == "unresolved_projection_labels"
