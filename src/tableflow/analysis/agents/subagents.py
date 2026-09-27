"""Sub-agent definitions used by the orchestrator's `Task` tool.

Each AgentDefinition declares its allowed MCP tools so the SDK can enforce
the safe whitelist when the orchestrator delegates work.
"""

from __future__ import annotations

from typing import Dict

from claude_agent_sdk import AgentDefinition

from ..config import RunConfig
from ..routing import AnalysisRoute
from ..prompts.system_prompts import (
    CROSSOVER_AGENT_SYSTEM,
    DATASOURCE_AGENT_SYSTEM,
)


_DATASOURCE_TOOLS = [
    "mcp__insight__describe_table",
    "mcp__insight__list_columns",
    "mcp__insight__list_sheets",
    "mcp__insight__pandas_query",
    "mcp__insight__groupby_agg",
    "mcp__insight__value_counts",
    "mcp__insight__topk",
    "mcp__insight__corr",
    "mcp__insight__time_series",
    "mcp__insight__list_sqlite_tables",
    "mcp__insight__read_sqlite_table",
    "mcp__insight__read_text_file",
]

_CROSSOVER_TOOLS = list(_DATASOURCE_TOOLS)


def build_subagents(
    cfg: RunConfig, route: AnalysisRoute | None = None
) -> Dict[str, AgentDefinition]:
    tools = [*_DATASOURCE_TOOLS]
    if cfg.effective_execution_backend != "disabled":
        tools.append("mcp__insight__execute_analysis")
        if cfg.scope_mode == "declared":
            tools.append("mcp__insight__prepare_analysis")
    language_rule = ""
    if route is not None:
        language_rule = (
            "\nAll user-facing findings and explanations must be in Simplified Chinese. "
            "Keep filenames and column names unchanged."
            if route.response_language == "zh-CN"
            else "\nAll user-facing findings and explanations must be in English."
        )
    return {
        "source_analyst": AgentDefinition(
            description=(
                "Answers one bounded analytical question against one source. "
                "Use for independent source work that can run in parallel."
            ),
            prompt=DATASOURCE_AGENT_SYSTEM + language_rule,
            tools=tools,
            model="inherit",
            maxTurns=cfg.subagent_max_turns,
        ),
        "cross_validator": AgentDefinition(
            description=(
                "Validates one material cross-source claim or calculation and "
                "reports disagreements, confidence, and caveats."
            ),
            prompt=CROSSOVER_AGENT_SYSTEM + language_rule,
            tools=list(tools),
            model="inherit",
            maxTurns=cfg.subagent_max_turns,
        ),
    }
