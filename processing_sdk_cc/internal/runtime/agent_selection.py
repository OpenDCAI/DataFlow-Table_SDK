from __future__ import annotations

from typing import Any


def select_orchestrator_system_prompt(default_prompt: str) -> str:
    """Standalone hook for prompt-policy experiments.

    The extracted SDK subproject keeps this hook local so it can be moved
    without depending on the historical experiment folder.
    """

    return default_prompt


def select_agent_definitions(cfg: Any, default_agents: dict[str, Any]) -> dict[str, Any]:
    return default_agents


def select_disallowed_tools(disallowed_tools: list[str]) -> list[str]:
    return list(disallowed_tools)
