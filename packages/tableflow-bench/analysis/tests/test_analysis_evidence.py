import asyncio
import json

import pytest

from tableflow.analysis.agents.orchestrator import (
    RunArtifacts, _ProgressEmitter, _build_hooks, _provenance_result, _tool_response_text,
)
from tableflow.analysis.insight_entry import _merge_attempt_artifacts, _serialize_artifacts
from tableflow.analysis.routing import plan_analysis


@pytest.mark.parametrize("response", [
    [{"type": "text", "text": '{"mean": 2.25}'}],
    {"content": [{"type": "text", "text": '{"mean": 2.25}'}]},
    '{"mean": 2.25}',
])
def test_tool_content_shapes_preserve_structured_result(response):
    assert json.loads(_tool_response_text(response)) == {"mean": 2.25}
    assert _provenance_result(response) == {"mean": 2.25}


def test_large_preview_keeps_handle_and_lineage_as_structured_evidence():
    payload = {"dataset_id": "dataset://view", "rows_matched": 500,
               "source": {"sheet": "Data", "encoding": "utf-8"},
               "lineage": [{"where": "region == 'west'"}],
               "rows": [{"value": i, "text": "x" * 100} for i in range(500)]}
    result = _provenance_result([{"type": "text", "text": json.dumps(payload)}])
    assert result["dataset_id"] == "dataset://view"
    assert result["source"]["sheet"] == "Data"
    assert result["lineage"] == payload["lineage"]
    assert result["rows_matched"] == 500
    assert result["evidence_truncated"] is True
    assert len(json.dumps(result)) < 8000


@pytest.mark.parametrize("response", [
    {"isError": True, "content": [{"type": "text", "text": "unsupported aggregation"}]},
    {"is_error": True, "content": [{"type": "text", "text": "unsupported aggregation"}]},
    [{"type": "text", "text": "ERROR: unsupported agg: std"}],
])
def test_failed_tool_is_logged_without_becoming_evidence(response):
    async def run():
        artifacts = RunArtifacts()
        emitter = _ProgressEmitter(artifacts, None)
        route = plan_analysis("What is the mean?", [{"category": "tabular"}])
        hooks = _build_hooks(emitter, route)
        data = {"tool_name": "mcp__insight__groupby_agg", "tool_use_id": "bad", "tool_input": {"path": "data.csv"}}
        await hooks["PreToolUse"][0].hooks[0](data, None, None)
        await hooks["PostToolUse"][0].hooks[0]({**data, "tool_response": response}, None, None)
        assert emitter.tool_call_count == 1  # Global attempt cap still applies.
        assert artifacts.evidence_ledger == []
        assert len(artifacts.tool_errors) == 1
        assert artifacts.tool_metrics[0]["success"] is False
        assert artifacts.events[-1]["status"] == "failed"

        good = {**data, "tool_use_id": "good", "tool_response": [{"type": "text", "text": '{"mean": 2.25}'}]}
        await hooks["PostToolUse"][0].hooks[0](good, None, None)
        assert artifacts.evidence_ledger[0]["result"] == {"mean": 2.25}
        assert artifacts.tool_metrics[-1]["success"] is True
        merged = _merge_attempt_artifacts([artifacts], RunArtifacts(attempt_id=2))
        assert len(_serialize_artifacts(merged)["tool_errors"]) == 1
    asyncio.run(run())


def test_sdk_failure_hook_is_accounted_without_duplicate_evidence():
    async def run():
        artifacts = RunArtifacts()
        emitter = _ProgressEmitter(artifacts, None)
        route = plan_analysis("mean", [{"category": "tabular"}])
        hooks = _build_hooks(emitter, route)
        data = {"tool_name": "mcp__insight__describe_table", "tool_use_id": "failed-read", "error": "decode failed"}
        await hooks["PreToolUse"][0].hooks[0](data, None, None)
        await hooks["PostToolUseFailure"][0].hooks[0](data, None, None)
        await hooks["PostToolUseFailure"][0].hooks[0](data, None, None)
        assert len(artifacts.tool_errors) == 1
        assert len(artifacts.tool_metrics) == 1
        assert artifacts.tool_metrics[0]["success"] is False
        assert not artifacts.evidence_ledger
        assert not emitter.tool_started
        assert emitter.tool_call_count == 1
    asyncio.run(run())
