"""Smoke test Claude Agent SDK connectivity through the configured endpoint."""

from __future__ import annotations

import asyncio
import os

import tableflow  # noqa: F401
from claude_agent_sdk import ClaudeAgentOptions, query


async def main() -> None:
    model = os.getenv("DF_ROUTER_MODEL") or "claude-sonnet-4-5"
    options = ClaudeAgentOptions(
        model=model,
        max_turns=1,
        env={"CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"},
    )
    async for message in query(prompt="Reply with exactly: OK", options=options):
        print(type(message).__name__, getattr(message, "subtype", None), getattr(message, "result", None) or getattr(message, "content", None))


if __name__ == "__main__":
    asyncio.run(main())
