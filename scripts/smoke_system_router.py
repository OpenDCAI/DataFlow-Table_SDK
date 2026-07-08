"""Smoke test the top-level DataFlowSystem router."""

from __future__ import annotations

import asyncio

import tableflow  # noqa: F401
from tableflow import DataFlowSystem


async def main() -> None:
    system = DataFlowSystem(max_turns=3)
    result = await system.run_async("hello", deep_thinking=False)
    print(result)


if __name__ == "__main__":
    asyncio.run(main())
