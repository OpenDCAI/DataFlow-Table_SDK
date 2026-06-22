"""Sub-agent definitions used by the orchestrator's `Task` tool.

Each AgentDefinition declares its allowed MCP tools so the SDK can enforce
the safe whitelist when the orchestrator delegates work.
"""

from __future__ import annotations

from typing import Dict

from claude_agent_sdk import AgentDefinition

from ..config import RunConfig
from ..prompts.system_prompts import (
    CROSSOVER_AGENT_SYSTEM,
    DATASOURCE_AGENT_SYSTEM,
)


_DATASOURCE_TOOLS = [
    "mcp__insight__describe_table",
    "mcp__insight__list_columns",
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


def build_subagents(cfg: RunConfig) -> Dict[str, AgentDefinition]:
    return {
        "datasource": AgentDefinition(
            description=(
                "Single-data-source analysis specialist. Inspects ONE tabular / "
                "sqlite / extracted-table file and returns 3-5 evidence-backed "
                "insights via the insight MCP tools."
            ),
            prompt=DATASOURCE_AGENT_SYSTEM,
            tools=_DATASOURCE_TOOLS,
            model="inherit",
            maxTurns=cfg.subagent_max_turns,
        ),
        "crossover": AgentDefinition(
            description=(
                "Cross-source numeric analysis specialist. Answers ratio / share "
                "/ join / before-after questions across two or more sources, "
                "validating every number with a follow-up tool call."
            ),
            prompt=CROSSOVER_AGENT_SYSTEM,
            tools=_CROSSOVER_TOOLS,
            model="inherit",
            maxTurns=cfg.subagent_max_turns,
        ),
    }
