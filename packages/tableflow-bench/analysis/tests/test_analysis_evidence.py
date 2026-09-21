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


@pytest.mark.parametrize("response", [
    {"isError": True, "content": [{"type": "text", "text": "unsupported aggregation"}]},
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
