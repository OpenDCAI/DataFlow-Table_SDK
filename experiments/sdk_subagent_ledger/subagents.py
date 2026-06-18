from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .prompts import (
    CODE_WRITER_SYSTEM,
    CRITIC_SYSTEM,
    CSV_SPECIALIST_SYSTEM,
    LESSON_REPLAY_SYSTEM,
    REPAIR_AGENT_SYSTEM,
    WORKBOOK_SPECIALIST_SYSTEM,
)


SUBAGENT_LEDGER_TOPOLOGY = "subagent_ledger"

PROCESSING_TOOLSET = [
    "mcp__table_processing__list_input_files",
    "mcp__table_processing__describe_tabular_input",
    "mcp__table_processing__preview_rows",
    "mcp__table_processing__column_stats",
    "mcp__table_processing__value_counts",
    "mcp__table_processing__infer_join_keys",
    "mcp__table_processing__inspect_workbook",
    "mcp__table_processing__inspect_sheet",
    "mcp__table_processing__formula_cells",
]

READ_ONLY_TABLE_TOOLS = list(PROCESSING_TOOLSET)
NO_TOOL_AGENT_TOOLS: list[str] = []


@dataclass(frozen=True)
class SubagentSpec:
    name: str
    description: str
    prompt: str
    tools: list[str]
    required_before_finalize: bool = True


def build_subagent_specs() -> list[SubagentSpec]:
    return [
        SubagentSpec(
            name="lesson_replay",
            description=(
                "Generic failure-memory specialist. Retrieves task-family lessons, "
                "common mistakes, and required self-checks without using task-id or gold."
            ),
            prompt=LESSON_REPLAY_SYSTEM,
            tools=NO_TOOL_AGENT_TOOLS,
        ),
        SubagentSpec(
            name="csv_specialist",
            description=(
                "CSV/table specialist. Inspects inputs and binds join, groupby, sort, "
                "pivot, numeric, null, and final projection contracts."
            ),
            prompt=CSV_SPECIALIST_SYSTEM,
            tools=READ_ONLY_TABLE_TOOLS,
        ),
        SubagentSpec(
            name="workbook_specialist",
            description=(
                "Workbook specialist. Inspects sheets, target ranges, formulas, styles, "
                "and preservation constraints."
            ),
            prompt=WORKBOOK_SPECIALIST_SYSTEM,
            tools=READ_ONLY_TABLE_TOOLS,
        ),
        SubagentSpec(
            name="code_writer",
            description=(
                "Deterministic implementation specialist that converts the specialist "
                "ledger into a final Python script draft."
            ),
            prompt=CODE_WRITER_SYSTEM,
            tools=READ_ONLY_TABLE_TOOLS,
        ),
        SubagentSpec(
            name="critic",
            description=(
                "Code and artifact discipline reviewer. Blocks raw/transformed mixups, "
                "join/order/projection mistakes, helper leaks, and workbook range errors."
            ),
            prompt=CRITIC_SYSTEM,
            tools=READ_ONLY_TABLE_TOOLS,
        ),
        SubagentSpec(
            name="repair_agent",
            description=(
                "Narrow repair specialist for execution/public artifact failures. "
                "Limits patches to explicit repair scopes."
            ),
            prompt=REPAIR_AGENT_SYSTEM,
            tools=READ_ONLY_TABLE_TOOLS,
            required_before_finalize=False,
        ),
    ]


def build_agent_definitions(*, effort: str = "low", max_turns: int = 10) -> dict[str, Any]:
    from claude_agent_sdk import AgentDefinition

    return {
        spec.name: AgentDefinition(
            description=spec.description,
            prompt=spec.prompt,
            tools=spec.tools,
            model="inherit",
            maxTurns=max_turns,
            effort=effort,
        )
        for spec in build_subagent_specs()
    }
