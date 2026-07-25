from pathlib import Path

import pandas as pd

from tableflow.extraction.agents.hybrid_sql_agent import HybridSQLAgent
from tableflow.extraction.agents.openai_sql_agent import OpenAISQLAgent
from tableflow.extraction.agents.sql_agent import ClaudeSQLAgent
from tableflow.extraction.config import ExtractionConfig
from tableflow.extraction.extraction_entry import ExtractionEntry
from tableflow.extraction.tools.core_tools import CoreToolContext


def _csv_spec(path: Path):
    return {
        "name": "scores",
        "type": "csv",
        "connection_config": {
            "file_path": str(path),
            "table_name": "scores",
        },
    }


def test_direct_execution_uses_shared_output_contract(tmp_path):
    path = tmp_path / "scores.csv"
    pd.DataFrame({"value": [2, 5, 3]}).to_csv(path, index=False)
    ctx = CoreToolContext(
        question="Return the maximum value.",
        datasource_specs=[_csv_spec(path)],
        required_columns=["max(value)"],
    )
    ctx.resolved_tool_policy = "direct_fast"

    result = ctx.execute_sql("SELECT MAX(value) AS max_value FROM scores")

    assert result.get("isError") is not True
    assert ctx.last_success["columns"] == ["max(value)"]
    assert ctx.last_success["data"] == [{"max(value)": 5}]


def test_direct_alias_normalizer_quotes_non_identifier_contract():
    sql = OpenAISQLAgent._normalize_sql_aliases(
        "SELECT MAX(value) AS max(value) FROM scores",
        ["max(value)"],
    )

    assert sql == 'SELECT MAX(value) AS "max(value)" FROM scores'


def test_direct_adaptive_context_uses_observable_schema_complexity():
    class _Context:
        required_columns = ["status"]
        schema_context = {
            "tables": [
                {
                    "name": "events",
                    "columns": [
                        {
                            "name": "field_7",
                            "dtype": "object",
                            "sample_values": ["Open", "Closed"],
                        }
                    ],
                }
            ]
        }

        def prepare_query_context(self, aspects):
            self.aspects = list(aspects)
            return {
                "recommended_plan_evidence": {},
                "evidence": {
                    "intent": {},
                    "semantics": {
                        "column_candidates": [],
                        "predicate_candidates": [],
                    },
                    "datasources": {
                        "datasource_set_evidence": {},
                        "join_hints": [],
                    },
                },
            }

    ctx = _Context()
    agent = OpenAISQLAgent(ExtractionConfig(fast_context_mode="adaptive"))

    agent._planning_evidence(ctx)

    assert ctx.aspects == ["intent", "semantics", "datasources"]


def test_repair_specialist_does_not_repeat_broad_discovery_tools():
    agent = ClaudeSQLAgent(ExtractionConfig())

    tools = agent._allowed_tools(policy="repair_specialist")

    assert tools[:2] == [
        "mcp__table_sql__validate_query_plan",
        "mcp__table_sql__execute_sql",
    ]
    assert "mcp__table_sql__get_schema_context" not in tools
    assert "mcp__table_sql__rank_datasources" not in tools


def test_image_only_policy_exposes_only_image_tools():
    agent = ClaudeSQLAgent(ExtractionConfig())
    ctx = CoreToolContext(
        question="Extract the table from this screenshot.",
        datasource_specs=[
            {
                "name": "screenshot",
                "type": "image",
                "connection_config": {
                    "file_path": "screenshot.png",
                },
            }
        ],
        required_columns=[],
    )

    policy = agent._resolve_tool_policy(ctx)
    tools = agent._allowed_tools(policy=policy)

    assert policy == "image_extraction"
    assert tools == [
        "mcp__table_sql__describe_image",
        "mcp__table_sql__extract_image_table",
        "mcp__table_sql__image_metadata",
    ]
    assert "execute_sql" not in " ".join(tools)


def test_mixed_modality_policy_keeps_image_and_sql_execution(tmp_path):
    csv_path = tmp_path / "scores.csv"
    pd.DataFrame({"name": ["alice"], "score": [7]}).to_csv(
        csv_path,
        index=False,
    )
    agent = ClaudeSQLAgent(ExtractionConfig())
    ctx = CoreToolContext(
        question="Compare the screenshot with the CSV.",
        datasource_specs=[
            {"name": "screenshot", "type": "image"},
            {
                "name": "scores",
                "type": "csv",
                "connection_config": {
                    "file_path": str(csv_path),
                    "table_name": "scores",
                },
            },
        ],
        required_columns=[],
    )

    policy = agent._resolve_tool_policy(ctx)
    tools = agent._allowed_tools(policy=policy)

    assert policy == "multimodal_extraction"
    assert "mcp__table_sql__execute_sql" in tools
    assert "mcp__table_sql__extract_image_table" in tools
    assert "mcp__table_sql__rank_datasources" not in tools


def test_mixed_modality_policy_respects_disabled_image_tools():
    agent = ClaudeSQLAgent(ExtractionConfig(enable_image_tools=False))

    tools = agent._allowed_tools(policy="multimodal_extraction")

    assert "mcp__table_sql__execute_sql" in tools
    assert not any("image" in tool for tool in tools)


def test_entry_enables_hybrid_and_keeps_explicit_claude_mode():
    hybrid_entry = ExtractionEntry(
        pipeline_mode="hybrid",
        fast_model_name="glm-4-flash",
        fast_api_base="https://gateway.example/v1",
        fast_api_key="test-key",
    )
    claude_entry = ExtractionEntry(pipeline_mode="claude")

    assert isinstance(hybrid_entry._build_agent(), HybridSQLAgent)
    assert hybrid_entry.config.repair_mode == "evidence_v2"
    assert isinstance(claude_entry._build_agent(), ClaudeSQLAgent)


def test_hybrid_requires_explicit_fast_path_credentials():
    entry = ExtractionEntry(
        pipeline_mode="hybrid",
        fast_api_base="",
        fast_api_key="",
    )
    entry.config.fast_api_base = None
    entry.config.fast_api_key = None

    try:
        entry._build_agent()
    except RuntimeError as exc:
        assert "EXTRACTION_FAST_API_BASE" in str(exc)
    else:
        raise AssertionError("hybrid mode should reject missing fast-path credentials")


def test_image_hybrid_entry_does_not_require_fast_path_credentials():
    entry = ExtractionEntry(
        pipeline_mode="hybrid",
        fast_api_base="",
        fast_api_key="",
    )
    entry.config.fast_api_base = None
    entry.config.fast_api_key = None

    agent = entry._build_agent(
        [{"name": "screenshot", "type": "image"}]
    )

    assert isinstance(agent, HybridSQLAgent)
