from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any

from tableflow.core.config import get_model


DEFAULT_ALLOWED_TOOLS = [
    "Task",
    "mcp__table_processing__list_input_files",
    "mcp__table_processing__describe_tabular_input",
    "mcp__table_processing__preview_rows",
    "mcp__table_processing__column_stats",
    "mcp__table_processing__value_counts",
    "mcp__table_processing__infer_join_keys",
    "mcp__table_processing__inspect_workbook",
    "mcp__table_processing__inspect_sheet",
    "mcp__table_processing__formula_cells",
]

DEFAULT_DISALLOWED_TOOLS = [
    "Bash",
    "Edit",
    "Write",
    "WebFetch",
    "WebSearch",
    "NotebookEdit",
]


@dataclass
class SDKProcessingConfig:
    model_name: str
    fallback_model: str | None = None
    max_turns: int = 24
    subagent_max_turns: int = 10
    repair_rounds: int = 1
    max_budget_usd: float | None = None
    task_budget_tokens: int | None = None
    permission_mode: str = "bypassPermissions"
    effort: str = "medium"
    thinking_enabled: bool = False
    max_thinking_tokens: int = 0
    bare_mode: bool = True
    isolate_claude_config: bool = True
    short_context_mode: bool = False
    stable_python_sandbox: bool = True
    allowed_tools: list[str] = field(default_factory=lambda: list(DEFAULT_ALLOWED_TOOLS))
    disallowed_tools: list[str] = field(default_factory=lambda: list(DEFAULT_DISALLOWED_TOOLS))
    extra_env: dict[str, str] = field(default_factory=dict)
    workspace_copy_limit_mb: int = 25
    execution_timeout_sec: int = 600
    max_repeated_semantic_blockers: int = 1
    explicit_subagent_prepass: bool = True

    @classmethod
    def from_state(cls, state: Any) -> "SDKProcessingConfig":
        request = state.get("request", {})
        model_name = (
            (request.get("model") if isinstance(request, dict) else getattr(request, "model", ""))
            or os.getenv("DF_PROCESSING_SDK_MODEL")
            or os.getenv("DF_MODEL")
            or get_model()
        )
        fallback_model = os.getenv("DF_PROCESSING_SDK_FALLBACK_MODEL") or None
        short_context_mode = os.getenv("DF_PROCESSING_SDK_SHORT_CONTEXT", "0").strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }
        allowed_tools = list(DEFAULT_ALLOWED_TOOLS)
        if short_context_mode:
            allowed_tools = [tool for tool in allowed_tools if tool != "Task"]
        return cls(
            model_name=model_name,
            fallback_model=fallback_model,
            max_turns=int(os.getenv("DF_PROCESSING_SDK_MAX_TURNS", "24")),
            subagent_max_turns=int(os.getenv("DF_PROCESSING_SDK_SUBAGENT_MAX_TURNS", "10")),
            repair_rounds=int(os.getenv("DF_PROCESSING_SDK_REPAIR_ROUNDS", "1")),
            max_budget_usd=_optional_float_env("DF_PROCESSING_SDK_MAX_BUDGET_USD"),
            task_budget_tokens=_optional_int_env("DF_PROCESSING_SDK_TASK_BUDGET_TOKENS"),
            permission_mode=os.getenv("DF_PROCESSING_SDK_PERMISSION_MODE", "bypassPermissions"),
            effort=os.getenv("DF_PROCESSING_SDK_EFFORT", "medium"),
            thinking_enabled=os.getenv("DF_PROCESSING_SDK_THINKING", "0").strip().lower()
            in {"1", "true", "yes", "on", "enabled"},
            max_thinking_tokens=_optional_int_env("DF_PROCESSING_SDK_MAX_THINKING_TOKENS") or 0,
            bare_mode=os.getenv("DF_PROCESSING_SDK_BARE_MODE", "1") not in {"0", "false", "False"},
            isolate_claude_config=os.getenv("DF_PROCESSING_SDK_ISOLATE_CONFIG", "1") not in {"0", "false", "False"},
            short_context_mode=short_context_mode,
            stable_python_sandbox=os.getenv("DF_PROCESSING_STABLE_SANDBOX", "1") not in {"0", "false", "False"},
            allowed_tools=allowed_tools,
            extra_env={},
            workspace_copy_limit_mb=int(os.getenv("DF_PROCESSING_SDK_COPY_LIMIT_MB", "25")),
            execution_timeout_sec=int(os.getenv("DF_PROCESSING_SDK_EXEC_TIMEOUT_SEC", "600")),
            max_repeated_semantic_blockers=int(os.getenv("DF_PROCESSING_SDK_MAX_REPEATED_SEMANTIC_BLOCKERS", "1")),
            explicit_subagent_prepass=os.getenv("DF_PROCESSING_SDK_EXPLICIT_SUBAGENT_PREPASS", "1") not in {"0", "false", "False"},
        )


def _optional_float_env(name: str) -> float | None:
    value = os.getenv(name)
    if value is None or str(value).strip() == "":
        return None
    try:
        parsed = float(value)
    except ValueError:
        return None
    return parsed if parsed > 0 else None


def _optional_int_env(name: str) -> int | None:
    value = os.getenv(name)
    if value is None or str(value).strip() == "":
        return None
    try:
        parsed = int(value)
    except ValueError:
        return None
    return parsed if parsed > 0 else None
