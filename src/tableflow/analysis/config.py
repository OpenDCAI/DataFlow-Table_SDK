"""Runtime configuration for dataflow_analysis.

Centralizes model defaults, paths, turn budgets, and safety knobs so the
orchestrator/sub-agents/MCP tools all share one source of truth.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from tableflow.core.config import get_model


DEFAULT_MODEL = get_model()
# Analysis deliberately uses one model end-to-end.  A second fallback model
# makes quality and latency unpredictable and conflicts with inherited
# sub-agent behavior.
DEFAULT_FALLBACK_MODEL = None

DEFAULT_BASE_SAVEDIR = "./tableflow_runs/analysis"

DEFAULT_MAX_TURNS = 26
DEFAULT_SUBAGENT_MAX_TURNS = 7
DEFAULT_REPAIR_MAX_TURNS = 0

DEFAULT_PERMISSION_MODE = "bypassPermissions"

ALLOWED_TOOLS_DEFAULT: List[str] = [
    "Agent",
    "Task",
    "mcp__insight__list_flag_inputs",
    "mcp__insight__describe_table",
    "mcp__insight__list_columns",
    "mcp__insight__list_sheets",
    "mcp__insight__execute_analysis",
    "mcp__insight__pandas_query",
    "mcp__insight__groupby_agg",
    "mcp__insight__value_counts",
    "mcp__insight__topk",
    "mcp__insight__corr",
    "mcp__insight__time_series",
    "mcp__insight__list_sqlite_tables",
    "mcp__insight__read_sqlite_table",
    "mcp__insight__read_text_file",
    "mcp__insight__describe_image",
    "mcp__insight__extract_image_table",
    "mcp__insight__image_metadata",
    "mcp__insight__plot_line",
    "mcp__insight__plot_bar",
    "mcp__insight__plot_pie",
    "mcp__insight__plot_scatter",
    "mcp__insight__plot_hist",
    "mcp__insight__plot_heatmap",
    "mcp__insight__plot_grouped_bar",
    "mcp__insight__plot_stacked_area",
    "mcp__insight__cite_evidence",
]

DISALLOWED_TOOLS_DEFAULT: List[str] = [
    "Bash",
    "Edit",
    "Write",
    "WebFetch",
    "WebSearch",
    "NotebookEdit",
]

PANDAS_QUERY_ROW_CAP = 50_000
DESCRIBE_SAMPLE_ROWS = 5
TEXT_FILE_MAX_CHARS = 8_000

META_FILENAMES = ("meta-info.json", "meta_info.json", "meta.json")
OUTPUT_SUBDIR = "output"


@dataclass
class RunConfig:
    """Per-run configuration carried into the orchestrator."""

    model_name: str = DEFAULT_MODEL
    fallback_model: Optional[str] = DEFAULT_FALLBACK_MODEL
    base_savedir: str = DEFAULT_BASE_SAVEDIR
    max_turns: int = DEFAULT_MAX_TURNS
    subagent_max_turns: int = DEFAULT_SUBAGENT_MAX_TURNS
    repair_max_turns: int = DEFAULT_REPAIR_MAX_TURNS
    permission_mode: str = DEFAULT_PERMISSION_MODE
    allowed_tools: List[str] = field(
        default_factory=lambda: list(ALLOWED_TOOLS_DEFAULT)
    )
    disallowed_tools: List[str] = field(
        default_factory=lambda: list(DISALLOWED_TOOLS_DEFAULT)
    )
    output_mode: str = "auto"
    extra_env: Dict[str, str] = field(default_factory=dict)
    sandbox_image: str | None = field(default_factory=lambda: os.environ.get("INSIGHT_SANDBOX_IMAGE") or None)
    execution_backend: str = field(default_factory=lambda: os.environ.get("INSIGHT_EXECUTION_BACKEND", "auto"))
    execution_budget: str = field(default_factory=lambda: os.environ.get("INSIGHT_EXECUTION_BUDGET", "balanced"))
    efficiency_mode: str = field(default_factory=lambda: os.environ.get("INSIGHT_EFFICIENCY_MODE", "off"))
    scope_mode: str = field(default_factory=lambda: os.environ.get("INSIGHT_SCOPE_MODE", "off"))
    sandbox_timeout_s: int = 60
    sandbox_max_calls: int = 3

    def __post_init__(self) -> None:
        if self.scope_mode not in {"off", "declared"}:
            raise ValueError("scope_mode must be off or declared")
        if self.efficiency_mode not in {"off", "compact"}:
            raise ValueError("efficiency_mode must be off or compact")
        if self.execution_budget not in {"balanced", "extended"}:
            raise ValueError("execution_budget must be balanced or extended")
        if self.execution_backend not in {"auto", "disabled", "docker", "local"}:
            raise ValueError("execution_backend must be auto, disabled, docker or local")
        # Keep the public field for backwards-compatible construction while
        # enforcing the single-model analysis policy.
        self.fallback_model = None

    @property
    def effective_execution_backend(self) -> str:
        if self.execution_backend == "auto":
            return "docker" if self.sandbox_image else "disabled"
        return self.execution_backend

    def savedir_for_flag(self, flag_name: str) -> Path:
        return Path(self.base_savedir) / flag_name

    @property
    def execution_max_calls(self) -> int:
        return max(self.sandbox_max_calls, 6) if self.execution_budget == "extended" else self.sandbox_max_calls
