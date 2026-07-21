"""Public entrypoint for the extraction SDK."""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Dict, Optional, Sequence

from .agents.sql_agent import ClaudeSQLAgent
from .config import ExtractionConfig
from tableflow.core.config import get_model
from tableflow.core.logging_setup import setup_logging

logger = logging.getLogger(__name__)


class ExtractionEntry:
    """Small wrapper around the Claude SDK SQL agent."""

    def __init__(
        self,
        model_name: str = "",
        base_savedir: str = "./HDRBench-Exp-Results/extraction_sdk",
        settings_path: Optional[str] = "_claude_settings.local.json",
        max_turns: int = 7,
    ) -> None:
        setup_logging()
        if not model_name:
            model_name = get_model()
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
        logger.info(
            "extraction start: model=%s, datasources=%d, types=%s, question=%r",
            self.config.model_name,
            len(datasource_specs),
            [s.get("type", "?") for s in datasource_specs],
            (question or "")[:120],
        )
        agent = ClaudeSQLAgent(self.config)
        try:
            result = asyncio.run(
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
                result = loop.run_until_complete(
                    agent.run(
                        question=question,
                        datasource_specs=datasource_specs,
                        required_columns=required_columns,
                    )
                )
            finally:
                loop.close()

        qrd = result.get("query_result_data") or {}
        logger.info(
            "extraction done: success=%s, rows=%s, sql=%r%s",
            result.get("success"),
            qrd.get("row_count"),
            (result.get("last_sql") or "")[:160],
            "" if result.get("success") else f", error={(result.get('error') or '')[:160]!r}",
        )
        return result
