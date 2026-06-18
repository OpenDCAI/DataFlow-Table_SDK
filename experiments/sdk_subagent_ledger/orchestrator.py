from __future__ import annotations

import os
from typing import Any

from .prompts import SUBAGENT_LEDGER_ORCHESTRATOR_SYSTEM
from .subagents import SUBAGENT_LEDGER_TOPOLOGY, build_agent_definitions


def requested_agent_topology() -> str:
    return os.getenv("DF_PROCESSING_SDK_SUBAGENT_TOPOLOGY", "baseline").strip().lower() or "baseline"


def use_subagent_ledger_topology() -> bool:
    return requested_agent_topology() in {SUBAGENT_LEDGER_TOPOLOGY, "ledger", "main_subagents"}


def select_orchestrator_system_prompt(default_prompt: str) -> str:
    if use_subagent_ledger_topology():
        return SUBAGENT_LEDGER_ORCHESTRATOR_SYSTEM
    return default_prompt


def select_agent_definitions(cfg: Any, default_agents: dict[str, Any]) -> dict[str, Any]:
    if not use_subagent_ledger_topology():
        return default_agents
    return build_agent_definitions(effort=cfg.effort, max_turns=cfg.subagent_max_turns)


def select_disallowed_tools(default_disallowed: list[str]) -> list[str]:
    tools = list(default_disallowed)
    if use_subagent_ledger_topology():
        for tool_name in (
            "Read",
            "Edit",
            "Write",
            "Bash",
            "WebFetch",
            "WebSearch",
            "NotebookEdit",
            "TodoWrite",
        ):
            if tool_name not in tools:
                tools.append(tool_name)
    return tools


def topology_metadata() -> dict[str, Any]:
    return {
        "topology": requested_agent_topology(),
        "subagent_ledger_enabled": use_subagent_ledger_topology(),
        "subagents": [
            "lesson_replay",
            "csv_specialist",
            "workbook_specialist",
            "code_writer",
            "critic",
            "repair_agent",
        ],
    }
