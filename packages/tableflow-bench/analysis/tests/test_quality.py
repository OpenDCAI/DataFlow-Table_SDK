import asyncio
from copy import deepcopy
import json
from pathlib import Path

import pandas as pd
import pytest

from tableflow.analysis.quality import QualityLedger, calculate, output_schema


def fixture():
    ledger = QualityLedger()
    ref = ledger.register("execute_analysis", {"result": {"means": [97.5, 97.4, 97.2, 96.9, 94.6, 93.4],
                                                        "line": 91.7, "trajectory": [0.926, 0.917, 0.931],
                                                        "missing": None, "a/b~c": 4}}, {"code": "trusted fixture"})
    claim = {"quote": "Network mean is 96.17%", "operation": "mean", "operands": [ref + "#/result/means"],
             "reported": 96.17, "decimals": 2, "unit": "%", "scope": "six peer lines, 2021", "method": "unweighted mean"}
    payload = {"answer": claim["quote"], "analysis_checks": {"coverage": [{"question": "Compare the lines", "status": "answered",
                                                                               "refs": [ref + "#/result/means"], "explanation": "Compared mean OTP"}], "claims": [claim]}}
    return ledger, ref, payload


def test_mean_contradiction_is_detected_without_gold():
    ledger, _, payload = fixture()
    assert ledger.audit(payload)["status"] == "registered_checks_passed"
    payload["answer"] = payload["analysis_checks"]["claims"][0]["quote"] = "Network mean is 95.5%"
    payload["analysis_checks"]["claims"][0]["reported"] = 95.5
    audit = ledger.audit(payload)
    assert audit["issues"][0]["expected"] == pytest.approx(96.1666667)
    assert audit["status"] == "issues"


def test_all_decrease_claim_rejects_counterexample():
    ledger, ref, payload = fixture()
    payload["answer"] = "All years decreased."
    payload["analysis_checks"]["claims"] = [{"quote": payload["answer"], "operation": "all_decreasing", "operands": [ref + "#/result/trajectory"],
                                              "reported": True, "decimals": 2, "unit": "fraction", "scope": "2020-2022", "method": "adjacent comparison"}]
    assert ledger.audit(payload)["issues"][0]["expected"] is False


@pytest.mark.parametrize("operation,values,expected", [("difference", [97.5, 91.7], 5.8), ("ratio", [2, 4], 0.5),
    ("percent_change", [100, 120], 20), ("to_percent", [0.92], 92), ("min", [[1, 2]], 1), ("max", [[1, 2]], 2),
    ("sum", [[1, 2]], 3), ("all_increasing", [[1, 2, 3]], True)])
def test_calculations(operation, values, expected):
    assert calculate(operation, values) == pytest.approx(expected)


@pytest.mark.parametrize("operation,values", [("ratio", [1, 0]), ("identity", [None]), ("mean", [[True, 1]]),
                                             ("all_decreasing", [[1]]), ("mean", [[float("nan")]])])
def test_missing_invalid_and_zero_denominator_are_not_verified(operation, values):
    with pytest.raises(ValueError):
        calculate(operation, values)


def test_evidence_is_immutable_and_session_local_with_json_pointer():
    ledger, ref, _ = fixture()
    assert ledger.resolve(ref + "#/result/a~1b~0c") == 4
    other, _, _ = fixture()
    with pytest.raises(ValueError):
        other.resolve(ref + "#/result/means")
    value = {"value": 1}
    new = ledger.register("compute", value, {})
    value["value"] = 99
    assert ledger.resolve(new + "#/value") == 1


def test_reference_errors_unquoted_claims_and_missing_coverage_flagged():
    ledger, ref, payload = fixture()
    payload["analysis_checks"]["claims"][0]["operands"] = [ref + "#/result/missing"]
    assert ledger.audit(payload)["issues"]
    payload["analysis_checks"]["claims"][0]["operands"] = ["invented#/x"]
    assert ledger.audit(payload)["issues"]
    payload["analysis_checks"]["claims"][0]["quote"] = "not in the report"
    assert "quote" in ledger.audit(payload)["issues"][0]["message"]
    assert ledger.audit({"answer": "42"})["status"] == "issues"


def test_unavailable_requires_disclosure_and_rounding_is_bounded():
    ledger, _, payload = fixture()
    payload["analysis_checks"]["coverage"][0].update(status="unavailable", explanation="No applicable rows")
    assert ledger.audit(payload)["issues"]
    payload["limitations"] = ["No applicable rows"]
    assert not ledger.audit(payload)["issues"]
    payload["analysis_checks"]["claims"][0]["reported"] = 96.18
    payload["answer"] = payload["analysis_checks"]["claims"][0]["quote"] = "Network mean is 96.18%"
    assert ledger.audit(payload)["issues"]


def test_quality_schema_opt_in_no_mutation_and_serializer_excludes_audit():
    from tableflow.analysis.prompts.system_prompts import ANALYSIS_OUTPUT_JSON_SCHEMA
    from tableflow_bench.analysis.evaluation import report_text
    schema = output_schema(ANALYSIS_OUTPUT_JSON_SCHEMA, True)
    assert "analysis_checks" in schema["required"]
    assert "analysis_checks" not in ANALYSIS_OUTPUT_JSON_SCHEMA["properties"]
    assert output_schema(ANALYSIS_OUTPUT_JSON_SCHEMA, False) is ANALYSIS_OUTPUT_JSON_SCHEMA
    assert report_text({"answer": "a", "analysis_checks": {"claims": [{"quote": "GOLD 42"}]}}) == "a"


def test_mcp_registers_only_successful_real_results(tmp_path):
    from mcp import types
    from tableflow.analysis.tools.insight_tools import build_insight_mcp_server
    pd.DataFrame({"v": [1, 2, 3]}).to_csv(tmp_path / "data.csv", index=False)
    ledger = QualityLedger()
    server = build_insight_mcp_server(workspace_root=tmp_path, quality_ledger=ledger)["instance"]
    async def check():
        async def call(args):
            return (await server.request_handlers[types.CallToolRequest](types.CallToolRequest(method="tools/call",
                params=types.CallToolRequestParams(name="pandas_query", arguments=args)))).root
        failed = await call({"path": "absent.csv"})
        assert failed.isError and not ledger.records
        response = await call({"path": "data.csv", "limit": 1})
        data = json.loads(response.content[0].text)
        assert not response.isError and len(ledger.records) == 1
        assert ledger.resolve(data["evidence_root"] + "#/rows/0/v") == 1
    asyncio.run(check())


@pytest.mark.parametrize("mode", ["fix", "empty", "failure", "regression"])
def test_review_one_attempt_persists_and_keeps_primary_status(monkeypatch, tmp_path, mode):
    from tableflow.analysis.agents import orchestrator as module
    from tableflow.analysis.config import RunConfig
    from tableflow.analysis.routing import plan_analysis
    ledger, _, payload = fixture()
    original = deepcopy(payload)
    payload["answer"] = payload["analysis_checks"]["claims"][0]["quote"] = "Network mean is 95.5%"
    payload["analysis_checks"]["claims"][0]["reported"] = 95.5
    art = module.RunArtifacts(result_status={"subtype": "success"})
    emitter = module._ProgressEmitter(art, None); emitter.quality_ledger = ledger
    calls = []
    async def repair(**kwargs):
        calls.append(kwargs)
        art.cost_usd += 0.1
        if mode == "failure":
            art.result_status = {"api_error_status": 401}
            raise RuntimeError("gateway failed")
        if mode == "empty":
            return {"answer": ""}
        if mode == "regression":
            return {"answer": "No claims"}
        return original
    monkeypatch.setattr(module, "_run_no_tool_structured", repair)
    result = asyncio.run(module._apply_quality_review(payload, "compare", str(tmp_path / "source"),
                         RunConfig(base_savedir=str(tmp_path / "results"), quality_mode="checked"),
                         plan_analysis("compare", [{"category": "tabular"}]), art, emitter))
    assert len(calls) == 1 and art.cost_usd == 0.1 and art.result_status == {"subtype": "success"}
    assert result["answer"] == (original["answer"] if mode == "fix" else payload["answer"])
    assert (Path(art.quality_audit["artifact_path"]) / "before.json").exists()


def test_effective_options_use_same_quality_schema_for_synthesis(tmp_path):
    from tableflow.analysis.agents import orchestrator as module
    from tableflow.analysis.config import RunConfig
    from tableflow.analysis.routing import plan_analysis
    cfg = RunConfig(quality_mode="checked", execution_backend="local")
    route = plan_analysis("mean", [{"category": "tabular"}])
    emitter = module._ProgressEmitter(module.RunArtifacts(), None)
    options = module._build_options(cfg, route, emitter, tmp_path)
    assert emitter.quality_ledger is not None
    assert "analysis_checks" in options.output_format["schema"]["required"]
    assert "analysis_checks" in module._build_no_tool_options(cfg, route, max_turns=3).output_format["schema"]["required"]
