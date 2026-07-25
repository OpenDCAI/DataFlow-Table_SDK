from scripts.run_extraction_regression_cases import (
    DEFAULT_CASE_ROOT,
    build_datasource_specs,
    build_summary,
    evaluate_result,
    load_manifest,
    prepare_generated_assets,
    validate_case_files,
)


def test_product_regression_manifest_is_complete():
    manifest = load_manifest(DEFAULT_CASE_ROOT / "cases.json")
    cases = manifest["cases"]
    prepare_generated_assets(DEFAULT_CASE_ROOT)

    assert len(cases) == 5
    assert validate_case_files(cases, DEFAULT_CASE_ROOT) == []
    assert {
        str(case["category"])
        for case in cases
    } == {
        "clean_multitable",
        "dirty_schema",
        "distractor_multisource",
        "image_table",
        "image_chart",
    }
    assert all(case["follow_ups"] for case in cases)
    assert all(case["checks"] for case in cases)


def test_manifest_builds_image_and_tabular_specs():
    manifest = load_manifest(DEFAULT_CASE_ROOT / "cases.json")
    cases = {case["id"]: case for case in manifest["cases"]}

    clean_specs = build_datasource_specs(
        cases["clean_customer_revenue"],
        DEFAULT_CASE_ROOT,
    )
    image_specs = build_datasource_specs(
        cases["table_screenshot_extract"],
        DEFAULT_CASE_ROOT,
    )

    assert len(clean_specs) == 2
    assert clean_specs[0]["connection_config"]["table_name"] == "customers"
    assert image_specs[0]["type"] == "image"
    assert "table_name" not in image_specs[0]["connection_config"]


def test_result_checks_separate_quality_and_latency():
    result = {
        "success": True,
        "query_result_data": {
            "columns": ["name"],
            "data": [{"name": "alice"}],
            "row_count": 1,
        },
        "hybrid_metrics": {"selected_phase": "fast"},
    }
    evaluation = evaluate_result(
        result,
        {
            "success": True,
            "required_columns": ["name"],
            "row_count": 1,
            "expected_cells": [{"column": "name", "value": "alice"}],
            "selected_phase": "fast",
            "max_latency_seconds": 1,
        },
        elapsed_seconds=2,
    )

    assert evaluation["passed"] is False
    assert evaluation["quality_passed"] is True
    assert evaluation["latency_passed"] is False


def test_summary_aggregates_tools_phases_and_percentiles():
    payload = build_summary(
        [
            {
                "passed": True,
                "quality_passed": True,
                "latency_passed": True,
                "elapsed_seconds": 1.0,
                "tool_counts": {"execute_sql": 1},
                "selected_phase": "fast",
                "total_tokens": 10,
                "semantic_risk_level": "low",
            },
            {
                "passed": False,
                "quality_passed": True,
                "latency_passed": False,
                "elapsed_seconds": 4.0,
                "tool_counts": {"extract_image_table": 1},
                "selected_phase": "image",
                "total_tokens": 20,
                "semantic_risk_level": "",
            },
        ]
    )

    summary = payload["summary"]
    assert summary["passed"] == 1
    assert summary["quality_passed"] == 2
    assert summary["p50_seconds"] == 1.0
    assert summary["p90_seconds"] == 4.0
    assert summary["tool_counts"] == {
        "execute_sql": 1,
        "extract_image_table": 1,
    }
    assert summary["phase_counts"] == {"fast": 1, "image": 1}
    assert summary["semantic_risk_counts"] == {
        "low": 1,
        "not_applicable": 1,
    }
