"""
Entry point executed inside the external sqlbot environment.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path


def _configure_env(payload: dict) -> None:
    os.environ.setdefault("OPENAI_API_KEY", payload.get("api_key") or os.getenv("DF_API_KEY", ""))
    os.environ.setdefault("OPENAI_API_BASE", payload.get("api_base") or os.getenv("DF_API_URL", ""))
    os.environ.setdefault("OPENAI_MODEL", payload.get("model") or os.getenv("DF_MODEL", "gpt-4o"))
    os.environ.setdefault("SECRET_KEY", "tableflows-extraction-secret")
    os.environ.setdefault(
        "DATABASE_URL",
        f"sqlite:///{Path(payload['repo_path']).resolve() / 'tableflows_sqlbot_bridge.db'}",
    )
    os.environ.setdefault("SQLBOT_AUTO_BOOTSTRAP", "0" if payload.get("disable_bootstrap", True) else "1")
    os.environ.setdefault("SQLBOT_FREEZE_LEARNING", "1" if payload.get("disable_learning", True) else "0")
    os.environ.setdefault("USE_QUERY_IMPROVEMENTS", "0")
    os.environ.setdefault("USE_CLARIFICATION", "0")
    os.environ.setdefault("RAG_ENABLE_TERMINOLOGY", "0")
    os.environ.setdefault("RAG_ENABLE_FEW_SHOT", "0")
    os.environ.setdefault("RAG_ENABLE_QUERY_REWRITE", "0")
    os.environ.setdefault("RAG_ENABLE_VALUE_RETRIEVER", "0")
    os.environ.setdefault("RAG_ENABLE_ANALYSIS_COT", "0")
    os.environ.setdefault("RAG_ENABLE_SCHEMA_RELATIONSHIP_HINTS", "0")
    os.environ.setdefault("RAG_ENABLE_SQL_PATTERN_HINTS", "0")
    os.environ.setdefault("RAG_ENABLE_VECTOR_TERMINOLOGY", "0")
    os.environ.setdefault("RAG_ENABLE_VECTOR_FEW_SHOT", "0")


async def _main(payload: dict) -> dict:
    repo_path = Path(payload["repo_path"]).resolve()
    if str(repo_path) not in sys.path:
        sys.path.insert(0, str(repo_path))

    _configure_env(payload)

    from backend.core.datasource_factory import create_datasource
    from backend.core.datasource_interface import DataSourceMetadata, DataSourceType
    from backend.agents.tools.datasource_manager import clear_datasource_cache, set_datasource_handler
    from backend.agents.sqlbot_agent import SQLBotAgent, OutputMode, DataFormat

    try:
        datasource_specs = payload.get("datasource_specs", [])
        if not datasource_specs:
            raise ValueError("No datasource specs provided to SQLBot bridge.")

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

        agent = SQLBotAgent(verbose=bool(payload.get("verbose", False)))
        result = await agent.run(
            datasource_id=int(payload["primary_datasource_id"]),
            question=str(payload["question"]),
            output_mode=OutputMode(str(payload.get("output_mode", "qa"))),
            data_format=DataFormat(str(payload.get("data_format", "json"))),
            selected_datasource_ids=payload.get("selected_datasource_ids"),
            execution_strategy=payload.get("execution_strategy"),
        )
        return {
            "success": bool(result.get("success", False)),
            "result": result,
        }
    finally:
        clear_datasource_cache()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--payload", required=True, help="Path to payload JSON")
    parser.add_argument("--result-file", required=True, help="Path to result JSON")
    args = parser.parse_args()

    payload = json.loads(Path(args.payload).read_text(encoding="utf-8"))
    result_file = Path(args.result_file)

    try:
        result = asyncio.run(_main(payload))
    except Exception as exc:
        result = {
            "success": False,
            "error": str(exc),
        }

    result_file.write_text(json.dumps(result, ensure_ascii=False, indent=2, default=str), encoding="utf-8")


if __name__ == "__main__":
    main()
