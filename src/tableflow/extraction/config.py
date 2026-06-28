"""Runtime defaults for the extraction SDK."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

from tableflow.core.vision import VISION_MODEL


DEFAULT_MODEL = os.environ.get("EXTRACTION_SDK_MODEL", "claude-sonnet-4-6")
DEFAULT_BASE_SAVEDIR = "./tableflow_runs/extraction"
DEFAULT_MAX_TURNS = int(os.environ.get("EXTRACTION_SDK_MAX_TURNS", "7"))
DEFAULT_PERMISSION_MODE = os.environ.get("EXTRACTION_SDK_PERMISSION_MODE", "dontAsk")
DEFAULT_SETTINGS_PATH = os.environ.get(
    "EXTRACTION_SDK_SETTINGS", "_claude_settings.local.json"
)

ALLOWED_TOOLS_DEFAULT: List[str] = [
    "mcp__table_sql__analyze_question",
    "mcp__table_sql__get_schema_context",
    "mcp__table_sql__infer_column_semantics",
    "mcp__table_sql__infer_query_semantics",
    "mcp__table_sql__infer_query_plan_hints",
    "mcp__table_sql__rank_datasources",
    "mcp__table_sql__plan_datasource_set",
    "mcp__table_sql__suggest_join_hints",
    "mcp__table_sql__validate_sql",
    "mcp__table_sql__validate_query_plan",
    "mcp__table_sql__execute_sql",
    "mcp__table_sql__diagnose_sql_result",
    "mcp__table_sql__describe_image",
    "mcp__table_sql__extract_image_table",
    "mcp__table_sql__image_metadata",
]

# File extensions recognised as images by the extraction pipeline.
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".bmp", ".webp"}


@dataclass
class ExtractionConfig:
    model_name: str = DEFAULT_MODEL
    base_savedir: str = DEFAULT_BASE_SAVEDIR
    max_turns: int = DEFAULT_MAX_TURNS
    permission_mode: str = DEFAULT_PERMISSION_MODE
    settings_path: Optional[str] = DEFAULT_SETTINGS_PATH
    allowed_tools: List[str] = field(default_factory=lambda: list(ALLOWED_TOOLS_DEFAULT))
    extra_env: Dict[str, str] = field(default_factory=dict)
    cost_model_name: Optional[str] = None
    inline_schema: bool = True
    compact_schema: bool = True
    enable_schema_tool: bool = False
    preview_rows: int = 3
    sample_values: int = 2
    structured_output: bool = False
    tool_policy: str = "baseline"
    semantic_judge_mode: str = "off"
    semantic_judge_api_base: Optional[str] = None
    semantic_judge_api_key: Optional[str] = None
    semantic_judge_model: str = "gpt-4.1"
    vision_model: str = VISION_MODEL
    enable_image_tools: bool = True

    def savedir_for_case(self, run_name: str, level: str, case_id: str) -> Path:
        return Path(self.base_savedir) / run_name / level / case_id
