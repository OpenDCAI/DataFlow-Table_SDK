"""Shared pytest fixtures and a lightweight claude_agent_sdk stub.

The three routes import claude_agent_sdk at module load. For unit tests of the
pure-logic layers (registry, adapters, core, batch) we stub it so the packages
import without the real dependency or any API access.
"""

from __future__ import annotations

import sys
import types

import pytest


def _install_sdk_stub() -> None:
    if "claude_agent_sdk" in sys.modules:
        return
    sdk = types.ModuleType("claude_agent_sdk")
    sdk.ClaudeAgentOptions = object
    sdk.ClaudeSDKClient = object
    sdk.create_sdk_mcp_server = lambda **kwargs: None
    sdk.query = lambda **kwargs: iter([])
    sdk.tool = lambda *args, **kwargs: (lambda fn: fn)

    class _AgentDefinition:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    sdk.AgentDefinition = _AgentDefinition
    sys.modules["claude_agent_sdk"] = sdk

    types_mod = types.ModuleType("claude_agent_sdk.types")
    for name in ("AssistantMessage", "ResultMessage", "TextBlock", "ToolUseBlock"):
        setattr(types_mod, name, object)
    sys.modules["claude_agent_sdk.types"] = types_mod


_install_sdk_stub()


@pytest.fixture
def sdk_stub():
    _install_sdk_stub()
    return sys.modules["claude_agent_sdk"]
