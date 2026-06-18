"""
In-process adapter for the external langgraph_sqlbot repository.

This is the preferred "real smart agent" integration path before full code
internalization. It imports and executes SQLBot directly in the current Python
process instead of spawning a subprocess.
"""

from __future__ import annotations

import asyncio
import os
import sys
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterator, Sequence


@dataclass
class SqlBotInProcessConfig:
    repo_path: str
    model: str
    api_base: str
    api_key: str
    disable_bootstrap: bool = True
    disable_learning: bool = True
    verbose: bool = False
    timeout_seconds: float = 60.0


def _purge_backend_modules() -> None:
    to_delete = [name for name in sys.modules if name == "backend" or name.startswith("backend.")]
    for name in to_delete:
        del sys.modules[name]


@contextmanager
def _sqlbot_runtime_env(config: SqlBotInProcessConfig) -> Iterator[Path]:
    repo_path = Path(config.repo_path).resolve()
    if not repo_path.exists():
        raise FileNotFoundError(f"SQLBot repo path not found: {repo_path}")

    old_cwd = Path.cwd()
    old_sys_path = list(sys.path)
    managed_keys = [
        "OPENAI_API_KEY",
        "OPENAI_API_BASE",
        "OPENAI_MODEL",
        "SECRET_KEY",
        "DATABASE_URL",
        "SQLBOT_AUTO_BOOTSTRAP",
        "SQLBOT_FREEZE_LEARNING",
        "USE_QUERY_IMPROVEMENTS",
        "USE_CLARIFICATION",
        "RAG_ENABLE_TERMINOLOGY",
        "RAG_ENABLE_FEW_SHOT",
        "RAG_ENABLE_QUERY_REWRITE",
        "RAG_ENABLE_VALUE_RETRIEVER",
        "RAG_ENABLE_ANALYSIS_COT",
        "RAG_ENABLE_SCHEMA_RELATIONSHIP_HINTS",
        "RAG_ENABLE_SQL_PATTERN_HINTS",
        "RAG_ENABLE_VECTOR_TERMINOLOGY",
        "RAG_ENABLE_VECTOR_FEW_SHOT",
    ]
    removed_df_keys = {key: os.environ.get(key) for key in ("DF_API_URL", "DF_API_KEY", "DF_MODEL")}
    previous_env = {key: os.environ.get(key) for key in managed_keys}

    try:
        os.chdir(repo_path)
        sys.path.insert(0, str(repo_path))

        for key in ("DF_API_URL", "DF_API_KEY", "DF_MODEL"):
            os.environ.pop(key, None)

        os.environ["OPENAI_API_KEY"] = config.api_key
        os.environ["OPENAI_API_BASE"] = config.api_base
        os.environ["OPENAI_MODEL"] = config.model
        os.environ["SECRET_KEY"] = "tableflows-inprocess-secret"
        os.environ["DATABASE_URL"] = f"sqlite:///{repo_path / 'tableflows_sqlbot_inprocess.db'}"
        os.environ["SQLBOT_AUTO_BOOTSTRAP"] = "0" if config.disable_bootstrap else "1"
        os.environ["SQLBOT_FREEZE_LEARNING"] = "1" if config.disable_learning else "0"
        os.environ["USE_QUERY_IMPROVEMENTS"] = "0"
        os.environ["USE_CLARIFICATION"] = "0"
        os.environ["RAG_ENABLE_TERMINOLOGY"] = "0"
        os.environ["RAG_ENABLE_FEW_SHOT"] = "0"
        os.environ["RAG_ENABLE_QUERY_REWRITE"] = "0"
        os.environ["RAG_ENABLE_VALUE_RETRIEVER"] = "0"
        os.environ["RAG_ENABLE_ANALYSIS_COT"] = "0"
        os.environ["RAG_ENABLE_SCHEMA_RELATIONSHIP_HINTS"] = "0"
        os.environ["RAG_ENABLE_SQL_PATTERN_HINTS"] = "0"
        os.environ["RAG_ENABLE_VECTOR_TERMINOLOGY"] = "0"
        os.environ["RAG_ENABLE_VECTOR_FEW_SHOT"] = "0"

        _purge_backend_modules()
        yield repo_path
    finally:
        _purge_backend_modules()
        os.chdir(old_cwd)
        sys.path[:] = old_sys_path

        for key, value in previous_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

        for key, value in removed_df_keys.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


class SqlBotInProcessAdapter:
    def __init__(self, config: SqlBotInProcessConfig):
        self.config = config

    async def run(
        self,
        *,
        question: str,
        datasource_specs: Sequence[Dict[str, Any]],
        primary_datasource_id: int,
        selected_datasource_ids: Sequence[int],
        output_mode: str,
        data_format: str,
        execution_strategy: str,
    ) -> Dict[str, Any]:
        with _sqlbot_runtime_env(self.config):
            from backend.core.datasource_factory import create_datasource
            from backend.core.datasource_interface import DataSourceMetadata, DataSourceType
            from backend.agents.tools import datasource_manager as datasource_manager_module
            from backend.agents.tools.datasource_manager import set_datasource_handler
            from backend.agents.sqlbot_agent import SQLBotAgent, OutputMode, DataFormat

            try:
                for spec in datasource_specs:
                    metadata = DataSourceMetadata(
                        id=str(spec["id"]),
                        name=spec["name"],
                        type=DataSourceType.from_code(spec["type"]),
                        connection_config=dict(spec.get("connection_config") or {}),
                        description=spec.get("description"),
                        tags=list(spec.get("tags") or []),
                    )
                    handler = create_datasource(metadata, auto_connect=True)
                    set_datasource_handler(int(spec["id"]), handler, bootstrap=False)

                agent = SQLBotAgent(verbose=self.config.verbose)
                result = await asyncio.wait_for(
                    agent.run(
                        datasource_id=int(primary_datasource_id),
                        question=str(question),
                        output_mode=OutputMode(str(output_mode)),
                        data_format=DataFormat(str(data_format)),
                        selected_datasource_ids=list(selected_datasource_ids),
                        execution_strategy=execution_strategy,
                    ),
                    timeout=self.config.timeout_seconds,
                )
                return {
                    "success": bool(result.get("success", False)),
                    "result": result,
                }
            finally:
                cache = getattr(datasource_manager_module, "_datasource_cache", {})
                for datasource_id, cached in list(cache.items()):
                    try:
                        handler = cached[0] if isinstance(cached, tuple) else cached
                        if handler and hasattr(handler, "disconnect"):
                            handler.disconnect()
                    except Exception:
                        pass
                    finally:
                        cache.pop(datasource_id, None)
