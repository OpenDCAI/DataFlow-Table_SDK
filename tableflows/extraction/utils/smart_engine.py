"""
Backward-compatible smart extraction wrapper.

This now delegates to the internal sqlbot_core agent so we only maintain one
intelligent SQL generation path inside the repository.
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, Sequence

from tableflows.extraction.sqlbot_core import InternalSQLBotAgent


def run_smart_extraction(
    *,
    question: str,
    datasource_specs: Sequence[Dict[str, Any]],
    output_mode: str,
    data_format: str,
    model: str,
    api_base: str,
    api_key: str,
    max_retries: int = 2,
) -> Dict[str, Any]:
    agent = InternalSQLBotAgent(
        model=model,
        api_base=api_base,
        api_key=api_key,
    )
    result = asyncio.run(
        agent.run(
            question=question,
            datasource_specs=datasource_specs,
            output_mode=output_mode,
            data_format=data_format,
            max_retries=max_retries,
        )
    )

    sql_history = list(result.get("sql_history", []) or [])
    if sql_history and sql_history[0].get("source", "").startswith("sqlbot_core"):
        for item in sql_history:
            item["source"] = item.get("source", "").replace("sqlbot_core", "smart", 1)
        result["sql_history"] = sql_history
    return result
