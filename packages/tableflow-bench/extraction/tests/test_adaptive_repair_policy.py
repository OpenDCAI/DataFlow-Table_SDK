"""Controlled SQL counterexamples; no network or benchmark gold in prompts."""

import asyncio
import copy
import json
from unittest.mock import patch

import pytest

from tableflow.extraction import ExtractionEntry
from tableflow.extraction.agents.hybrid_sql_agent import HybridSQLAgent
from tableflow.extraction.agents.repair_agent import ClaudeRepairAgent
from tableflow.extraction.config import ExtractionConfig
from tableflow.extraction.core.repair_policy import public_result_checks
from tableflow.extraction.tools.core_tools import CoreToolContext
from tableflow.extraction.tools.repair_tools import RepairToolContext, build_repair_mcp_server


@pytest.fixture(autouse=True)
def offline():
    with patch("requests.sessions.Session.request", side_effect=AssertionError("No network")):
        yield


def payload(response):
    return json.loads(response["content"][0]["text"])


def make_context(tmp_path, sql, *, text="region,amount\nEast,10\nEast,5\nWest,20\n",
                 required=None, documentation="", mode="adaptive_evidence", budget=2, contract_mode="enforce"):
    path = tmp_path / "items.csv"
    path.write_text(text, encoding="utf-8")
    specs = [{"name": "items", "type": "csv", "connection_config": {"file_path": str(path), "table_name": "items"}}]
    core = CoreToolContext(question="Return total amount per region", datasource_specs=specs,
        required_columns=required or [], semantic_context=documentation)
    core.execute_sql(sql)
    fast = {"success": core.last_success is not None, "last_sql": sql, "error": core.last_error,
            "query_result_data": core.last_success, "sql_history": core.sql_history}
    reasons = HybridSQLAgent._rejection_reasons(fast, required or [])
    if mode == "adaptive_evidence" and fast["success"]:
        public, _ = public_result_checks(fast, documentation, contract_mode=contract_mode)
        reasons.extend(public)
    return RepairToolContext(question=core.question, datasource_specs=specs, required_columns=required or [],
        fast_result=fast, escalation_reasons=reasons, semantic_context=documentation,
        output_contract_mode=contract_mode, config=ExtractionConfig(repair_policy_mode=mode,
            repair_max_evidence_calls=budget))


def test_group_error_routes_to_grain_diagnostic_then_executes_repair(tmp_path):
    context = make_context(tmp_path, "SELECT region, SUM(amount) AS total FROM items", required=["region", "total"])
    assert context.packet.failure_class == "aggregation_or_order"
    tool, evidence = ClaudeRepairAgent._precompute_evidence(context)
    assert tool == "inspect_repair_evidence"
    assert payload(evidence)["select_grains"][0]["group_by"] == []
    response = context.submit_repair("SELECT region, SUM(amount) AS total FROM items GROUP BY region",
        "Nonaggregate region has no grouping", "Group at the requested region grain")
    assert payload(response)["success"]
    assert sorted(context.core.last_success["data"], key=lambda row: row["region"]) == [
        {"region": "East", "total": 15}, {"region": "West", "total": 20}]


def test_nonjoin_cast_has_observed_invalid_values_not_automatic_row_drop(tmp_path):
    context = make_context(tmp_path, "SELECT id FROM items WHERE CAST(code AS INTEGER) > 10",
        text="id,code\n1,unknown\n2,12\n", required=["id"])
    evidence = payload(context.inspect_repair_evidence())
    cast = evidence["cast_observations"][0]
    assert cast["invalid_nonnull_count"] == 1 and cast["invalid_samples"] == ["unknown"]
    assert cast["complete"] and evidence["diagnostic_status"] == "issue_observed"
    assert not context.repair_candidates and context.submission_count == 0


def test_parser_diagnostic_does_not_load_all_sources_again(tmp_path):
    context = make_context(tmp_path, "SELECT ( FROM items")
    with patch.object(context, "_load_frames", side_effect=AssertionError("No extra full scan")):
        tool, response = ClaudeRepairAgent._precompute_evidence(context)
    assert tool == "inspect_repair_evidence" and payload(response)["parse_error"]


@pytest.mark.parametrize("budget", [1, 2])
def test_inconclusive_precompute_does_not_hide_fallback_and_honors_total_budget(tmp_path, budget):
    context = make_context(tmp_path, "SELECT id FROM items WHERE CAST(code AS INTEGER) > 10",
        text="id,code\n1,unknown\n2,12\n", budget=budget)
    class StopBeforeSdk(Exception):
        pass
    with patch("tableflow.extraction.agents.repair_agent.RepairToolContext", return_value=context), \
         patch("tableflow.extraction.agents.repair_agent._load_sdk_symbols", side_effect=StopBeforeSdk), \
         pytest.raises(StopBeforeSdk):
        asyncio.run(ClaudeRepairAgent(context.config).run(question=context.question,
            datasource_specs=context.datasource_specs, fast_result=context.fast_result,
            escalation_reasons=context.escalation_reasons))
    assert "inspect_repair_evidence" in context.allowed_tools and "submit_repair" in context.allowed_tools
    response = payload(context.inspect_repair_evidence("source_search"))
    assert response.get("success") is (budget == 2)
    assert context.evidence_calls == budget
    cached = payload(context.inspect_repair_evidence())
    assert cached["cached"] and context.evidence_calls == budget


def contract_doc(**contract):
    return json.dumps({"explicit_caller_output_contract": contract})


@pytest.mark.parametrize("constraint,text,sql", [
    ({"unique": [["region"]]}, "region,amount\nEast,10\nEast,5\n", "SELECT region, amount FROM items"),
    ({"not_null": ["region"]}, "region,amount\n,10\nEast,5\n", "SELECT region, amount FROM items"),
    ({"minimum_rows": 3}, "region,amount\nEast,10\nWest,5\n", "SELECT region, amount FROM items"),
])
def test_executable_nonempty_public_violations_now_trigger_repair(tmp_path, constraint, text, sql):
    context = make_context(tmp_path, sql, text=text, documentation=contract_doc(**constraint))
    assert context.fast_result["success"]
    assert "public_output_contract_violated" in context.escalation_reasons
    assert context.packet.failure_class == "public_result_violation"
    evidence = payload(context.inspect_repair_evidence())
    assert evidence["public_result_checks"]["output_contract"]["status"] == "violated"


def test_still_violating_repair_is_not_success_and_must_change_again(tmp_path):
    context = make_context(tmp_path, "SELECT region, amount FROM items",
        documentation=contract_doc(unique=[["region"]]))
    context.inspect_repair_evidence()
    bad = context.submit_repair("SELECT region, amount FROM items ORDER BY amount",
        "Duplicate entity keys", "Order by amount")
    assert not payload(bad)["success"] and context.core.last_success is None
    good = context.submit_repair("SELECT region, SUM(amount) AS amount FROM items GROUP BY region",
        "Task requests one aggregate per region", "Use requested region aggregation rather than row deduplication")
    assert payload(good)["success"] and context.submission_count == 2


def test_observe_mode_does_not_turn_public_constraint_into_enforcement(tmp_path):
    context = make_context(tmp_path, "SELECT region, amount FROM items",
        documentation=contract_doc(unique=[["region"]]), contract_mode="observe")
    assert not context.escalation_reasons


def test_documented_equation_inconsistency_triggers_without_inventing_business_rule(tmp_path):
    doc = json.dumps({"columns": [{"name": "net", "description": "This is the difference of `gross` and `refunds`."},
                                {"name": "gross"}, {"name": "refunds"}]})
    context = make_context(tmp_path, "SELECT gross, refunds, gross + refunds AS net FROM items",
        text="gross,refunds\n10,2\n20,5\n", documentation=doc)
    assert "documented_metric_inconsistent" in context.escalation_reasons
    before = copy.deepcopy(context.fast_result)
    context.inspect_repair_evidence()
    assert context.fast_result == before
    assert public_result_checks(context.fast_result, "Return accurate figures")[0] == []


def test_empty_review_requires_evidence_and_preserves_sql(tmp_path):
    sql = "SELECT id FROM items WHERE status = 'paid'"
    context = make_context(tmp_path, sql, text="id,status\n1,pending\n2,pending\n", required=["id"])
    assert not payload(context.accept_empty_result("The requested paid population does not exist in this source"))["success"]
    context.explain_empty_result(context.packet.normalized_sql)
    response = payload(context.accept_empty_result("Both rows are pending; the question asks paid orders, so keep its filter"))
    assert response["success"] and response["row_count"] == 0
    result = context.result_payload()
    assert result["empty_result_reviewed"] and result["success"]
    assert result["last_sql"] == sql and result["query_result_data"]["data"] == []


def test_empty_cannot_bypass_minimum_population_contract(tmp_path):
    context = make_context(tmp_path, "SELECT id FROM items WHERE status='paid'",
        text="id,status\n1,pending\n", required=["id"], documentation=contract_doc(minimum_rows=1))
    context.explain_empty_result(context.packet.normalized_sql)
    assert not payload(context.accept_empty_result("No paid orders exist; do not broaden the user population"))["success"]


def test_source_fallback_finds_seventh_table_without_full_scan(tmp_path):
    context = make_context(tmp_path, "SELECT region FROM items WHERE region='Ava'", required=["region"])
    context.question = "Return Ava"
    import pandas as pd
    for index in range(7):
        name = "archive" if index == 6 else f"decoy_{index}"
        context.core.schema_context["tables"].append({"name": name, "rows": 1, "columns": [{"name": "name"}]})
        context.core.profile_samples[name] = pd.DataFrame({"name": ["Ava" if index == 6 else "Other"]})
    with patch.object(context, "_load_frames", side_effect=AssertionError("No extra full scan")):
        response = payload(context.inspect_repair_evidence("source_search"))
    assert any(hit["table"] == "archive" for hit in response["source_hits"])


class Fast:
    def __init__(self, result):
        self.result = result
    def run(self, **kwargs):
        return copy.deepcopy(self.result)


class Repair:
    supports_evidence_repair = True
    def __init__(self, result):
        self.result, self.calls = result, []
    async def run(self, **kwargs):
        self.calls.append(kwargs)
        return copy.deepcopy(self.result)


@pytest.mark.parametrize("mode,expected_calls", [("legacy", 0), ("adaptive_evidence", 1)])
def test_hybrid_routes_public_violation_to_repair_not_only_posthoc_failure(mode, expected_calls):
    fast = {"success": True, "last_sql": "SELECT id FROM items", "query_result_data":
        {"columns": ["id"], "row_count": 2, "data": [{"id": 1}, {"id": 1}]}}
    fixed = {"success": True, "last_sql": "SELECT id FROM items GROUP BY id", "query_result_data":
        {"columns": ["id"], "row_count": 1, "data": [{"id": 1}]}}
    repair = Repair(fixed)
    agent = HybridSQLAgent(ExtractionConfig(repair_policy_mode=mode), fast_agent=Fast(fast), repair_agent=repair)
    result = asyncio.run(agent.run(question="Return each ID once", datasource_specs=[], required_columns=["id"],
        semantic_context=contract_doc(unique=[["id"]])))
    assert result["success"] and len(repair.calls) == expected_calls


def test_normal_result_does_not_add_any_model_call():
    good = {"success": True, "last_sql": "SELECT id FROM items", "query_result_data":
        {"columns": ["id"], "row_count": 2, "data": [{"id": 1}, {"id": 2}]}}
    repair = Repair(good)
    agent = HybridSQLAgent(ExtractionConfig(repair_policy_mode="adaptive_evidence"), fast_agent=Fast(good), repair_agent=repair)
    result = asyncio.run(agent.run(question="Return IDs", datasource_specs=[], required_columns=["id"],
        semantic_context=contract_doc(unique=[["id"]])))
    assert result["success"] and not repair.calls


def test_policy_is_explicit_and_mcp_registers_only_allowed_tools(tmp_path):
    assert ExtractionEntry(repair_policy_mode="adaptive_evidence").config.repair_policy_mode == "adaptive_evidence"
    with pytest.raises(ValueError):
        ExtractionConfig(repair_policy_mode="typo")
    context = make_context(tmp_path, "SELECT region FROM items WHERE amount > 100")
    with patch("tableflow.extraction.tools.repair_tools.create_sdk_mcp_server", side_effect=lambda **kwargs: kwargs):
        server = build_repair_mcp_server(context)
    names = {item.name for item in server["tools"]}
    assert names == set(context.allowed_tools)
    assert "accept_empty_result" in names and "verify_join_path" not in names


def test_mechanical_normalization_does_not_lose_adaptive_diagnostics(tmp_path):
    context = make_context(tmp_path, 'SELECT "items.region", SUM(amount) AS total FROM items',
                           required=["region", "total"])
    assert context.packet.mechanical_changes
    assert context.try_mechanical_repair() is None
    assert context.packet.failure_class == "aggregation_or_order"
    assert "inspect_repair_evidence" in context.allowed_tools


def test_mechanical_success_cannot_bypass_public_constraints(tmp_path):
    context = make_context(tmp_path, 'SELECT "items.region", amount FROM items',
                           documentation=contract_doc(unique=[["region"]]))
    assert context.try_mechanical_repair() is None
    assert context.packet.failure_class == "public_result_violation"
    assert context.core.last_success is None


def test_hybrid_does_not_trust_a_repair_claim_of_contract_pass():
    bad = {"success": True, "last_sql": "SELECT id FROM items", "query_result_data":
        {"columns": ["id"], "row_count": 2, "data": [{"id": 1}, {"id": 1}]},
        "output_contract_validation": {"status": "passed"}}
    repair = Repair(bad)
    agent = HybridSQLAgent(ExtractionConfig(repair_policy_mode="adaptive_evidence"),
                           fast_agent=Fast(bad), repair_agent=repair)
    result = asyncio.run(agent.run(question="Return each ID once", datasource_specs=[], required_columns=["id"],
        semantic_context=contract_doc(unique=[["id"]])))
    assert not result["success"] and len(repair.calls) == 1
    assert "public_output_contract_violated" in result["hybrid_metrics"]["repair_rejection_reasons"]


def test_partial_result_and_malformed_constraint_are_not_silent_passes():
    partial = {"query_result_data": {"columns": ["id"], "row_count": 2, "data": [{"id": 1}]}}
    assert public_result_checks(partial, contract_doc(unique=[["id"]]))[0] == ["public_output_contract_unverified"]
    assert public_result_checks(partial, contract_doc(unique="id"))[0] == ["public_output_contract_unverified"]


def test_hybrid_can_finish_reviewed_empty_without_faking_nonempty():
    empty = {"success": True, "last_sql": "SELECT id FROM items WHERE status='paid'", "query_result_data":
        {"columns": ["id"], "row_count": 0, "data": []}}
    repair = Repair({**empty, "empty_result_reviewed": True})
    agent = HybridSQLAgent(ExtractionConfig(repair_policy_mode="adaptive_evidence"),
                           fast_agent=Fast(empty), repair_agent=repair)
    result = asyncio.run(agent.run(question="Return paid IDs", datasource_specs=[], required_columns=["id"]))
    assert result["success"] and result["query_result_data"]["row_count"] == 0
    assert len(repair.calls) == 1


def test_join_diagnostic_counts_huge_fanout_without_materializing_join(tmp_path):
    import pandas as pd
    context = make_context(tmp_path, "SELECT region FROM items WHERE amount > 100")
    context._frames = {"left": pd.DataFrame({"id": [1] * 10000 + [2] * 10000}),
                       "right": pd.DataFrame({"id": [1] * 10000 + [2] * 10000})}
    with patch("pandas.DataFrame.merge", side_effect=AssertionError("No quadratic join")), \
         patch.object(context, "_repair_join_candidates", return_value=[]):
        result = payload(context.verify_join_path("left", "id", "right", "id"))
    assert result["join_rows"] == 200000000 and result["fan_out"] == 10000


@pytest.mark.parametrize("mode,expected_calls,success", [("enforce", 1, True), ("observe", 0, True)])
def test_entry_passes_contract_mode_into_real_hybrid_controller(mode, expected_calls, success):
    bad = {"success": True, "last_sql": "SELECT id FROM items", "query_result_data":
        {"columns": ["id"], "row_count": 2, "data": [{"id": 1}, {"id": 1}]}}
    good = {"success": True, "last_sql": "SELECT id FROM items GROUP BY id", "query_result_data":
        {"columns": ["id"], "row_count": 1, "data": [{"id": 1}]}}
    repair = Repair(good)
    agent = HybridSQLAgent(ExtractionConfig(repair_policy_mode="adaptive_evidence"),
                           fast_agent=Fast(bad), repair_agent=repair)
    entry = ExtractionEntry(repair_policy_mode="adaptive_evidence")
    with patch.object(entry, "_build_agent", return_value=agent):
        result = entry.extract(question="Return IDs once", datasource_specs=[], required_columns=["id"],
            output_contract={"unique": [["id"]]}, output_contract_mode=mode)
    assert result["success"] is success and len(repair.calls) == expected_calls
