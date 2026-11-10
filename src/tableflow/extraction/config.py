"""Runtime defaults for the extraction SDK."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

from tableflow.core.config import get_model
from tableflow.core.file_types import IMAGE_SUFFIXES
from tableflow.core.vision import VISION_MODEL


DEFAULT_MODEL = get_model()
DEFAULT_BASE_SAVEDIR = "./tableflow_runs/extraction"
DEFAULT_MAX_TURNS = int(os.environ.get("EXTRACTION_SDK_MAX_TURNS", "7"))
DEFAULT_PERMISSION_MODE = os.environ.get("EXTRACTION_SDK_PERMISSION_MODE", "dontAsk")
DEFAULT_TOOL_POLICY = os.environ.get("EXTRACTION_SDK_TOOL_POLICY", "baseline")
DEFAULT_PIPELINE_MODE = os.environ.get("EXTRACTION_PIPELINE_MODE", "hybrid")
DEFAULT_REPAIR_MODE = os.environ.get(
    "EXTRACTION_REPAIR_MODE",
    "evidence_v2",
)
DEFAULT_SETTINGS_PATH = os.environ.get(
    "EXTRACTION_SDK_SETTINGS", "_claude_settings.local.json"
)

ALLOWED_TOOLS_DEFAULT: List[str] = [
    "mcp__table_sql__analyze_question",
    "mcp__table_sql__get_schema_context",
    "mcp__table_sql__infer_column_semantics",
    "mcp__table_sql__infer_query_semantics",
    "mcp__table_sql__infer_query_plan_hints",
    "mcp__table_sql__prepare_query_context",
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
IMAGE_EXTS = IMAGE_SUFFIXES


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
    tool_policy: str = DEFAULT_TOOL_POLICY
    semantic_judge_mode: str = "off"
    semantic_judge_api_base: Optional[str] = None
    semantic_judge_api_key: Optional[str] = None
    semantic_judge_model: str = DEFAULT_MODEL
    vision_model: str = VISION_MODEL
    enable_image_tools: bool = True
    pipeline_mode: str = DEFAULT_PIPELINE_MODE
    fast_model_name: Optional[str] = None
    fast_api_base: Optional[str] = None
    fast_api_key: Optional[str] = None
    fast_context_mode: str = "adaptive"
    fast_semantic_review: bool = False
    fast_semantic_planning: bool = False
    fast_evidence_checks: bool = False
    fast_column_alignment: bool = False
    fast_population_review: bool = False
    fast_role_bridge: bool = False
    fast_precision_review: bool = False
    fast_singular_grain: bool = False
    fast_descriptive_binding: bool = False
    fast_request_timeout_seconds: float = 90.0
    fast_max_output_tokens: int = 1200
    format_retry_max_output_tokens: Optional[int] = None
    allow_eof_object_closure: bool = False
    repair_mode: str = DEFAULT_REPAIR_MODE
    # Multi-turn SQL refinement: rejected fast attempts are fed back (SQL +
    # result preview + reasons) for up to N regeneration rounds before the
    # heavier repair escalation. 0 disables the loop.
    fast_retry_rounds: int = 2
    repair_policy_mode: str = "legacy"
    repair_high_risk_gate: bool = False
    repair_max_evidence_calls: int = 1
    repair_max_submissions: int = 2
    repair_compact_context: bool = True
    repair_auto_submit_candidates: bool = True
    semantic_contract_mode: str = "enforce"
    fast_candidate_mode: str = "off"

    def __post_init__(self) -> None:
        if self.repair_policy_mode not in {"legacy", "adaptive_evidence"}:
            raise ValueError("repair_policy_mode must be legacy or adaptive_evidence")

    def savedir_for_case(self, run_name: str, level: str, case_id: str) -> Path:
        return Path(self.base_savedir) / run_name / level / case_id
