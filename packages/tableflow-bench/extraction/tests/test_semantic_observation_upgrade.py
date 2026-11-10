"""Real SQL, bounded source observations, negative controls and delivery checks."""

import asyncio
import json
from unittest.mock import patch

import duckdb
import pandas as pd
import pytest

from tableflow.extraction import ExtractionEntry
from tableflow.extraction.agents.hybrid_sql_agent import HybridSQLAgent
from tableflow.extraction.config import ExtractionConfig
from tableflow.extraction.core.delivery_contract import check_delivery
from tableflow.extraction.core.public_constraints import public_column_contract, merge_contracts
from tableflow.extraction.core.semantic_observations import inspect_sql_activity, activity_review_reasons
from tableflow.extraction.tools.core_tools import CoreToolContext
from tableflow.extraction.tools.repair_tools import RepairToolContext


@pytest.fixture(autouse=True)
def offline():
    with patch("requests.sessions.Session.request", side_effect=AssertionError("No network")):
        yield


def payload(response):
    return json.loads(response["content"][0]["text"])


def runtime(tmp_path, text, sql, question="Return the requested region count", docs=""):
    file = tmp_path / "items.csv"
    file.write_text(text, encoding="utf-8")
    specs = [{"name": "items", "type": "csv", "connection_config": {"file_path": str(file), "table_name": "items"}}]
    context = CoreToolContext(question=question, datasource_specs=specs, semantic_context=docs,
                              semantic_observation_mode="review")
    context.execute_sql(sql)
    result = {"success": context.last_success is not None, "last_sql": sql, "error": context.last_error,
              "query_result_data": context.last_success, "sql_history": context.sql_history}
    return specs, context, result


def test_scalar_zero_with_observed_spelling_variant_is_reviewable(tmp_path):
    sql = "SELECT COUNT(*) AS n FROM items WHERE region='East Bohemia'"
    _, core, result = runtime(tmp_path, "region\neast Bohemia\nPrague\n", sql)
    assert result["success"] and result["query_result_data"]["data"] == [{"n": 0}]
    assert HybridSQLAgent._rejection_reasons(result, []) == []
    assert activity_review_reasons(result) == ["semantic_observation_review_required"]
    report = core.sql_history[-1]["result_quality"]["semantic_observations"]
    assert report["observations"][0]["observed_variants"] == ["east Bohemia"]


@pytest.mark.parametrize("sql,values", [
    ("SELECT COUNT(*) FROM items WHERE region='Atlantis'", ["Prague"]),
    ("SELECT COUNT(*) FROM items WHERE region='East Bohemia'", ["East Bohemia", "east Bohemia"]),
    ("SELECT COUNT(*) FROM items WHERE region='East Bohemia' OR region='Prague'", ["east Bohemia"]),
    ("SELECT COUNT(*) FROM items WHERE NOT region='East Bohemia'", ["east Bohemia"]),
])
def test_zero_and_exact_values_are_not_blindly_errors(sql, values):
    report = inspect_sql_activity(sql, {"items": pd.DataFrame({"region": values})})
    assert not report["review_required"]


def test_regex_double_escape_activity_and_cte_scope():
    sql = r"WITH cleaned AS (SELECT regexp_replace(title, ' \\([0-9]{4}\\)$', '') AS title FROM items) SELECT * FROM cleaned"
    report = inspect_sql_activity(sql, {"items": pd.DataFrame({"title": ["Movie (2000)", "Film (2001)"]})})
    regex = report["observations"][0]
    assert regex["pattern_matches"] == 0 and regex["values_changed"] == 0
    assert regex["escape_diagnostic_matches"] == 2 and report["review_required"]


@pytest.mark.parametrize("sql", [
    r"SELECT regexp_replace(title, ' \\([0-9]{4}\\)$', '') FROM items",
    r"SELECT regexp_replace(title, ' \\([0-9]{4}\\)$', '') FROM (SELECT name AS title FROM items) t",
])
def test_regex_noop_without_supporting_evidence_or_resolvable_source_is_not_error(sql):
    assert not inspect_sql_activity(sql, {"items": pd.DataFrame({"title": ["Already clean"], "name": ["Film (2001)"]})})["review_required"]


def test_cte_shadow_does_not_bind_to_unrelated_physical_source():
    sql = "WITH items AS (SELECT 'Other' AS region) SELECT * FROM items WHERE region='East Bohemia'"
    assert not inspect_sql_activity(sql, {"items": pd.DataFrame({"region": ["east Bohemia"]})})["review_required"]


def test_probe_budget_and_samples_are_bounded():
    samples = {"items": pd.DataFrame({"region": ["Prague"] * 128 + ["east Bohemia"]})}
    assert not inspect_sql_activity("SELECT * FROM items WHERE region='East Bohemia'", samples)["review_required"]
    report = inspect_sql_activity("SELECT * FROM items WHERE region='A' AND region='B'", samples, maximum_probes=1)
    assert report["probes"] == 1 and report["probe_budget_reached"]


def test_review_can_retain_intentional_case_sensitive_count_without_rewriting(tmp_path):
    sql = "SELECT COUNT(*) AS n FROM items WHERE region='East Bohemia'"
    specs, _, fast = runtime(tmp_path, "region\neast Bohemia\n", sql)
    repair = RepairToolContext(question="Count exact case-sensitive East Bohemia only", datasource_specs=specs,
        required_columns=["n"], fast_result=fast, escalation_reasons=activity_review_reasons(fast),
        config=ExtractionConfig(repair_policy_mode="adaptive_evidence", repair_max_evidence_calls=2))
    repair.inspect_repair_evidence()
    assert payload(repair.accept_observed_result("The user explicitly requires exact case-sensitive matching, so the zero count is intentional"))["success"]
    result = repair.result_payload()
    assert result["last_sql"] == sql and not activity_review_reasons(result)
    result["sql_history"][-1]["result_quality"]["semantic_observations"]["evidence_sha256"] = "changed"
    assert activity_review_reasons(result) == ["semantic_observation_review_required"]
    result["last_sql"] += " "
    assert result["semantic_review_acceptance"]["sql_sha256"] != __import__(
        "tableflow.extraction.core.semantic_observations", fromlist=["sql_hash"]).sql_hash(result["last_sql"])


def test_soft_acceptance_cannot_override_hard_not_null_contract(tmp_path):
    docs = json.dumps({"explicit_caller_output_contract": {"not_null": ["missing"]}})
    sql = "SELECT COUNT(*) AS n, CAST(NULL AS VARCHAR) AS missing FROM items WHERE region='East Bohemia'"
    specs, _, fast = runtime(tmp_path, "region\neast Bohemia\n", sql, docs=docs)
    repair = RepairToolContext(question="Return region", datasource_specs=specs, required_columns=[],
        fast_result=fast, escalation_reasons=activity_review_reasons(fast), semantic_context=docs,
        config=ExtractionConfig(repair_policy_mode="adaptive_evidence", repair_max_evidence_calls=2))
    repair.inspect_repair_evidence()
    from tableflow.extraction.core.repair_policy import public_result_checks
    assert public_result_checks(fast, docs)[0] == ["public_output_contract_violated"]
    assert not payload(repair.accept_observed_result("Accept the observed case variant even though data is missing"))["success"]


def test_public_tests_extraction_does_not_guess_from_descriptions_or_conditional_tests():
    docs = json.dumps({"public_model_contract": {"columns": [
        {"name": "id", "tests": ["unique", {"not_null": {}}]},
        {"name": "label", "description": "Always unique and nonempty", "data_tests": [
            {"not_null": {"config": {"where": "active", "severity": "warn"}}}, "custom.unique"]}]}})
    contract, receipt = public_column_contract(docs)
    assert contract["not_null"] == ["id"] and contract["unique"] == [["id"]]
    assert len(receipt["evidence"]) == 2 and len(receipt["skipped"]) == 2
    assert public_column_contract("The output must be correct")[0] is None


def test_public_constraints_merge_preserves_explicit_requirements():
    public, _ = public_column_contract(json.dumps({"public_model_contract": {"columns": [{"name": "id", "tests": ["unique"]}]}}))
    merged = merge_contracts({"required_columns": ["id"], "not_null": ["id"], "minimum_rows": 1}, public)
    assert merged["minimum_rows"] == 1 and merged["not_null"] == ["id"] and merged["unique"] == [["id"]]


def test_entry_activates_public_test_contract_without_extra_model_call(tmp_path):
    specs, _, fast = runtime(tmp_path, "id\n1\n1\n", "SELECT id FROM items")
    class Fast:
        def run(self, **kwargs):
            return fast
    class Repair:
        supports_evidence_repair = True
        calls = 0
        async def run(self, **kwargs):
            self.calls += 1
            return {"success": True, "last_sql": "SELECT id FROM items GROUP BY id", "query_result_data":
                    {"columns": ["id"], "row_count": 1, "data": [{"id": 1}]}}
    repair = Repair()
    agent = HybridSQLAgent(ExtractionConfig(repair_policy_mode="adaptive_evidence"), fast_agent=Fast(), repair_agent=repair)
    entry = ExtractionEntry(repair_policy_mode="adaptive_evidence")
    docs = json.dumps({"public_model_contract": {"columns": [{"name": "id", "tests": ["unique"]}]}})
    with patch.object(entry, "_build_agent", return_value=agent):
        result = entry.extract(question="Return each ID once", datasource_specs=specs, semantic_context=docs)
    assert result["success"] and repair.calls == 1 and result["public_constraint_receipt"]["evidence"]


def test_delivery_checks_metadata_read_only_and_missing_target(tmp_path):
    database = tmp_path / "project.duckdb"
    with duckdb.connect(str(database)) as connection:
        connection.execute("CREATE TABLE results(id INTEGER)")
    original = database.read_bytes()
    contract = {"required_relations": [{"database": "project.duckdb", "name": "results", "required_columns": ["id"]}]}
    assert check_delivery(tmp_path, contract)["status"] == "passed"
    assert database.read_bytes() == original
    contract["required_relations"][0]["name"] = "missing"
    assert check_delivery(tmp_path, contract)["issues"][0]["kind"] == "missing_relation"


@pytest.mark.parametrize("relative", ["../outside.csv", "../../elsewhere.duckdb"])
def test_delivery_paths_cannot_escape_workspace(tmp_path, relative):
    with pytest.raises(ValueError):
        check_delivery(tmp_path, {"required_files": [relative]})


def test_delivery_missing_columns_and_files(tmp_path):
    with duckdb.connect(str(tmp_path / "project.duckdb")) as connection:
        connection.execute("CREATE TABLE results(id INTEGER)")
    result = check_delivery(tmp_path, {"required_files": ["missing.sql"], "required_relations": [
        {"database": "project.duckdb", "name": "results", "required_columns": ["name"]}]})
    assert {issue["kind"] for issue in result["issues"]} == {"missing_or_empty_file", "missing_relation_columns"}


@pytest.mark.parametrize("mode", ["native_tools", "legacy_json"])
def test_project_finish_rejects_missing_target_and_can_continue_within_same_budget(tmp_path, mode):
    from extraction.spider2_dbt.runner import OurDbtGenerator
    from extraction.spider2_dbt.models import Spider2DbtTask
    generator = OurDbtGenerator(model="offline", api_base="http://offline.invalid/v1", api_key="offline",
        dbt_executable="dbt", max_turns=2, agent_mode=mode, completion_grace_turns=0,
        delivery_contract={"required_relations": [{"database": "project.duckdb", "name": "result"}]})
    calls = []
    def request(messages, *args, **kwargs):
        calls.append(list(messages))
        if len(calls) == 2:
            assert "delivery_contract_not_satisfied" in json.dumps(messages[-1])
            with duckdb.connect(str(tmp_path / "project.duckdb")) as connection:
                connection.execute("CREATE TABLE result(id INTEGER)")
        decision = {"action": "finish", "arguments": {"path": "models/result.sql"},
                    "tool_call": {"id": "finish1", "type": "function", "function": {
                        "name": "finish", "arguments": json.dumps({"path": "models/result.sql"})}}}
        if mode == "native_tools":
            return decision, {}, {"role": "assistant", "content": ""}
        return decision, {}
    with patch.object(generator, "_request_native_tools" if mode == "native_tools" else "_request_action", side_effect=request):
        answer, _, history = generator.run(Spider2DbtTask("sample", "Create the result table", "DBT"), workspace=tmp_path)
    assert answer == "models/result.sql" and len(calls) == 2
    assert history[0]["response"]["error_type"] == "delivery_contract_not_satisfied"
    assert generator.runtime_metadata["delivery_validation"]["status"] == "passed"


@pytest.mark.parametrize("missing", [False, True])
def test_stage_exposes_new_policy_and_checks_published_artifact(tmp_path, missing):
    from tableflow.system.stages import run_extraction_stage
    captured = {}
    class Entry:
        def __init__(self, **kwargs):
            captured.update(kwargs)
        def extract(self, **kwargs):
            return {"success": True, "query_result_data": {"columns": ["id"], "row_count": 1, "data": [{"id": 1}]}}
    context = {"work_dir": str(tmp_path)}
    with patch("tableflow.extraction.ExtractionEntry", Entry):
        result = asyncio.run(run_extraction_stage({"question": "Return IDs", "datasource_specs": [
            {"name": "items", "type": "csv", "connection_config": {"file_path": "unused.csv"}}],
            "repair_policy_mode": "adaptive_evidence", "repair_max_evidence_calls": 2,
            "delivery_contract": {"required_files": ["extracted.csv", *(["missing.csv"] if missing else [])]}}, context))
    assert captured["repair_policy_mode"] == "adaptive_evidence" and captured["repair_max_evidence_calls"] == 2
    assert result["success"] is (not missing)
    assert ("extracted_artifact" in context) is (not missing)
    assert result["delivery_validation"]["status"] == ("violated" if missing else "passed")
    if missing:
        assert result["error_type"] == "delivery_contract_not_satisfied" and result["publication"]["status"] == "rejected"


def test_project_actions_repairs_missing_delivery_after_materialization(tmp_path):
    from extraction.spider2_dbt.runner import OurDbtGenerator
    from extraction.spider2_dbt.models import Spider2DbtTask
    generator = OurDbtGenerator(model="offline", api_base="http://offline.invalid/v1", api_key="offline",
        dbt_executable="dbt", max_turns=6, agent_mode="project_actions", completion_grace_turns=0,
        delivery_contract={"required_files": ["models/result.sql"], "required_relations": [
            {"database": "project.duckdb", "name": "result", "required_columns": ["id"]}]})
    decisions = [
        {"action": "write_file", "arguments": {"path": "models/result.sql", "content": "SELECT 1 AS id"}},
        {"action": "run_dbt", "arguments": {"command": "run"}},
        {"action": "finish", "arguments": {"path": "models/result.sql"}},
        {"action": "write_file", "arguments": {"path": "models/result.sql", "content": "SELECT 2 AS id"}},
        {"action": "run_dbt", "arguments": {"command": "run"}},
        {"action": "finish", "arguments": {"path": "models/result.sql"}},
    ]
    dbt_calls = []
    def dbt(workspace, arguments):
        dbt_calls.append(arguments)
        if len(dbt_calls) == 2:
            with duckdb.connect(str(tmp_path / "project.duckdb")) as connection:
                connection.execute("CREATE TABLE result(id INTEGER)")
        return {"success": True, "validation_success": True}
    with patch.object(generator, "_request_action", side_effect=[(decision, {}) for decision in decisions]) as calls, \
         patch.object(generator, "_run_dbt", side_effect=dbt):
        answer, _, history = generator.run(Spider2DbtTask("sample", "Create the result table", "DBT"), workspace=tmp_path)
    assert answer == "models/result.sql" and calls.call_count == 6 and len(dbt_calls) == 2
    assert history[2]["response"]["error_type"] == "delivery_contract_not_satisfied"
    assert generator.runtime_metadata["delivery_validation"]["status"] == "passed"


@pytest.mark.parametrize("mode", ["native_tools", "legacy_json"])
def test_missing_delivery_does_not_expand_model_step_budget(tmp_path, mode):
    from extraction.spider2_dbt.runner import OurDbtGenerator
    from extraction.spider2_dbt.models import Spider2DbtTask
    generator = OurDbtGenerator(model="offline", api_base="http://offline.invalid/v1", api_key="offline",
        dbt_executable="dbt", max_turns=1, agent_mode=mode, completion_grace_turns=0,
        delivery_contract={"required_files": ["missing.sql"]})
    decision = {"action": "finish", "arguments": {"path": "missing.sql"}}
    response = (decision, {}, {"content": "DBT_FINAL: missing.sql"}) if mode == "native_tools" else (decision, {})
    with patch.object(generator, "_request_native_tools" if mode == "native_tools" else "_request_action", return_value=response) as calls:
        answer, _, _ = generator.run(Spider2DbtTask("sample", "Produce the deliverable", "DBT"), workspace=tmp_path)
    assert answer == ""
    assert calls.call_count == 1 and generator.runtime_metadata["step_budget_exhausted"]
