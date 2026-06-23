"""Public entrypoint for the extraction SDK."""

from __future__ import annotations

import asyncio
from typing import Any, Dict, Optional, Sequence

from .agents.sql_agent import ClaudeSQLAgent
from .config import ExtractionConfig


class ExtractionEntry:
    """Small wrapper around the Claude SDK SQL agent."""

    def __init__(
        self,
        model_name: str = "claude-sonnet-4-5",
        base_savedir: str = "./HDRBench-Exp-Results/extraction_sdk",
        settings_path: Optional[str] = "_claude_settings.local.json",
        max_turns: int = 7,
    ) -> None:
        self.config = ExtractionConfig(
            model_name=model_name,
            base_savedir=base_savedir,
            settings_path=settings_path,
            max_turns=max_turns,
        )

    def extract(
        self,
        *,
        question: str,
        datasource_specs: Sequence[Dict[str, Any]],
        required_columns: Optional[Sequence[str]] = None,
    ) -> Dict[str, Any]:
        agent = ClaudeSQLAgent(self.config)
        try:
            return asyncio.run(
                agent.run(
                    question=question,
                    datasource_specs=datasource_specs,
                    required_columns=required_columns,
                )
            )
        except RuntimeError as exc:
            if "asyncio.run() cannot be called" not in str(exc):
                raise
            loop = asyncio.new_event_loop()
            try:
                return loop.run_until_complete(
                    agent.run(
                        question=question,
                        datasource_specs=datasource_specs,
                        required_columns=required_columns,
                    )
                )
            finally:
                loop.close()
