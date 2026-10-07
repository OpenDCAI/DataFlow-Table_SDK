from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from tableflow.core.config import (
    claude_base_url_for,
    claude_sdk_env,
    get_api_key,
    get_base_url,
    get_model as _get_model,
)


PRODUCTION_PUBLIC_FINALIZER_MODES = ("contract_only", "off")


def normalize_public_finalizer_mode(value: str | None) -> str:
    mode = str(value or "contract_only").strip().lower() or "contract_only"
    if mode not in PRODUCTION_PUBLIC_FINALIZER_MODES:
        allowed = ", ".join(PRODUCTION_PUBLIC_FINALIZER_MODES)
        raise ValueError(
            f"public_finalizer_mode must be one of: {allowed}. "
            "Semantic-mutating legacy finalizers are not available in the production runtime."
        )
    return mode


def resolve_api_key() -> str:
    """Thin delegate: credential resolution lives in tableflow.core.config."""
    return get_api_key()


def resolve_base_url() -> str:
    """Thin delegate: credential resolution lives in tableflow.core.config."""
    return get_base_url()


def resolve_public_finalizer_mode() -> str:
    return normalize_public_finalizer_mode(
        os.getenv("DF_PROCESSING_SDK_PUBLIC_FINALIZER_MODE", "contract_only")
    )


def _optional_positive_float_env(name: str) -> float | None:
    value = os.getenv(name)
    if value is None or not value.strip():
        return None
    try:
        parsed = float(value)
    except ValueError:
        return None
    return parsed if parsed > 0 else None


def _optional_positive_int_env(name: str) -> int | None:
    value = os.getenv(name)
    if value is None or not value.strip():
        return None
    try:
        parsed = int(value)
    except ValueError:
        return None
    return parsed if parsed > 0 else None


@dataclass
class ProcessingClaudeSDKConfig:
    model_name: str = field(default_factory=_get_model)
    provider_protocol: str = field(default_factory=lambda: os.getenv(
        "DF_PROCESSING_SDK_PROVIDER_PROTOCOL", "claude_agent_sdk",
    ).strip().lower())
    chat_max_output_tokens: int = field(default_factory=lambda: int(os.getenv(
        "DF_PROCESSING_SDK_CHAT_MAX_OUTPUT_TOKENS", "16000",
    )))
    chat_temperature: float = field(default_factory=lambda: float(os.getenv(
        "DF_PROCESSING_SDK_CHAT_TEMPERATURE", "0",
    )))
    chat_reasoning_effort: str | None = field(default_factory=lambda: os.getenv(
        "DF_PROCESSING_SDK_CHAT_REASONING_EFFORT", "",
    ).strip() or None)
    fallback_model: str | None = field(default_factory=lambda: os.getenv("DF_PROCESSING_SDK_FALLBACK_MODEL") or None)
    analysis_model: str = field(
        default_factory=lambda: os.getenv("DF_PROCESSING_SDK_ANALYSIS_MODEL") or _get_model()
    )
    fast_model: str = field(
        default_factory=lambda: os.getenv("DF_PROCESSING_SDK_FAST_MODEL") or _get_model()
    )
    node_model_routing: bool = field(
        default_factory=lambda: os.getenv("DF_PROCESSING_SDK_NODE_MODEL_ROUTING", "0")
        not in {"0", "false", "False", "no", "off"}
    )
    api_key: str = field(default_factory=resolve_api_key)
    base_url: str = field(default_factory=resolve_base_url)
    output_root: Path = field(default_factory=lambda: Path(os.getenv("DF_PROCESSING_SDK_RUN_ROOT", "runs")))
    max_turns: int = field(default_factory=lambda: int(os.getenv("DF_PROCESSING_SDK_MAX_TURNS", "24")))
    subagent_max_turns: int = field(default_factory=lambda: int(os.getenv("DF_PROCESSING_SDK_SUBAGENT_MAX_TURNS", "10")))
    repair_rounds: int = field(default_factory=lambda: int(os.getenv("DF_PROCESSING_SDK_REPAIR_ROUNDS", "1")))
    max_budget_usd: float | None = field(
        default_factory=lambda: _optional_positive_float_env("DF_PROCESSING_SDK_MAX_BUDGET_USD")
    )
    task_budget_tokens: int | None = field(
        default_factory=lambda: _optional_positive_int_env("DF_PROCESSING_SDK_TASK_BUDGET_TOKENS")
    )
    execution_timeout_sec: int = field(default_factory=lambda: int(os.getenv("DF_PROCESSING_SDK_EXEC_TIMEOUT_SEC", "600")))
    # One monotonic deadline shared by preparation, provider turns, repairs and
    # final delivery.  A candidate/script timeout remains a per-operation cap.
    task_total_timeout_sec: int = field(
        default_factory=lambda: int(os.getenv(
            "DF_PROCESSING_SDK_TASK_TOTAL_TIMEOUT_SEC",
            "0",
        ))
    )
    thinking_enabled: bool = field(default_factory=lambda: os.getenv("DF_PROCESSING_SDK_THINKING", "1") not in {"0", "false", "False"})
    max_thinking_tokens: int = field(default_factory=lambda: int(os.getenv("DF_PROCESSING_SDK_MAX_THINKING_TOKENS", "4096")))
    effort: str = field(default_factory=lambda: os.getenv("DF_PROCESSING_SDK_EFFORT", "medium"))
    prompt_cache_key: str = field(default_factory=lambda: os.getenv("DF_PROCESSING_SDK_PROMPT_CACHE_KEY", "dataflow-processing-sdk"))
    script_replay_enabled: bool = field(
        default_factory=lambda: os.getenv("DF_PROCESSING_SDK_SCRIPT_REPLAY", "0") in {"1", "true", "True", "yes"}
    )
    script_replay_library: Path | None = field(
        default_factory=lambda: Path(os.getenv("DF_PROCESSING_SDK_SCRIPT_REPLAY_LIBRARY"))
        if os.getenv("DF_PROCESSING_SDK_SCRIPT_REPLAY_LIBRARY")
        else None
    )
    script_replay_accept_after_exec: bool = field(
        default_factory=lambda: os.getenv("DF_PROCESSING_SDK_SCRIPT_REPLAY_ACCEPT_AFTER_EXEC", "1")
        not in {"0", "false", "False"}
    )
    script_replay_respect_finalizer: bool = field(
        default_factory=lambda: os.getenv("DF_PROCESSING_SDK_SCRIPT_REPLAY_RESPECT_FINALIZER", "1")
        not in {"0", "false", "False"}
    )
    script_replay_only: bool = field(
        default_factory=lambda: os.getenv("DF_PROCESSING_SDK_SCRIPT_REPLAY_ONLY", "0") in {"1", "true", "True", "yes"}
    )
    public_finalizer_mode: str = field(
        default_factory=resolve_public_finalizer_mode
    )
    semantic_acceptance_gate: bool = field(
        default_factory=lambda: os.getenv("DF_PROCESSING_SDK_SEMANTIC_GATE", "1")
        not in {"0", "false", "False", "no", "off"}
    )
    explicit_subagent_prepass: bool = field(
        default_factory=lambda: os.getenv("DF_PROCESSING_SDK_EXPLICIT_SUBAGENT_PREPASS", "0")
        not in {"0", "false", "False", "no"}
    )
    stable_python_sandbox: bool = field(
        default_factory=lambda: os.getenv("DF_PROCESSING_STABLE_SANDBOX", "1")
        not in {"0", "false", "False", "no", "off"}
    )
    candidate_probe_enabled: bool = field(
        default_factory=lambda: os.getenv("DF_PROCESSING_SDK_CANDIDATE_PROBE", "1")
        not in {"0", "false", "False", "no", "off"}
    )
    candidate_probe_max_executions: int = field(
        default_factory=lambda: max(
            0, int(os.getenv("DF_PROCESSING_SDK_CANDIDATE_PROBE_MAX", "5"))
        )
    )
    candidate_probe_timeout_sec: int = field(
        default_factory=lambda: max(
            1, int(os.getenv("DF_PROCESSING_SDK_CANDIDATE_PROBE_TIMEOUT_SEC", "180"))
        )
    )
    excel_recalculation_mode: str = field(
        default_factory=lambda: os.getenv("DF_PROCESSING_SDK_EXCEL_RECALC", "auto").strip().lower()
        or "auto"
    )
    excel_executable: str = field(
        default_factory=lambda: os.getenv("DF_PROCESSING_SDK_EXCEL_EXE", "").strip()
    )
    workspace_copy_limit_mb: int = field(
        default_factory=lambda: int(os.getenv("DF_PROCESSING_SDK_COPY_LIMIT_MB", "25"))
    )
    sheet_role_isolation: bool = field(
        default_factory=lambda: os.getenv("DF_PROCESSING_SDK_SHEET_ROLE_ISOLATION", "0")
        in {"1", "true", "True", "yes", "on", "enabled"}
    )
    legacy_shadow_diagnostics: bool = field(
        default_factory=lambda: os.getenv(
            "DF_PROCESSING_SDK_LEGACY_SHADOW_DIAGNOSTICS", "0"
        )
        in {"1", "true", "True", "yes", "on", "enabled"}
    )
    best_of_n: int = field(
        default_factory=lambda: int(os.getenv("DF_PROCESSING_SDK_BEST_OF_N", "1"))
    )
    candidate_temperature_diversity: float = field(
        default_factory=lambda: float(os.getenv("DF_PROCESSING_SDK_CANDIDATE_TEMP_DIVERSITY", "0.5"))
    )
    dual_candidate_mode: str = field(
        default_factory=lambda: os.getenv("DF_PROCESSING_SDK_DUAL_CANDIDATE", "off").strip().lower()
        or "off"
    )
    dual_candidate_abstain_repair_seed: bool = field(
        default_factory=lambda: os.getenv("DF_PROCESSING_SDK_DUAL_CANDIDATE_ABSTAIN_REPAIR", "0")
        in {"1", "true", "True", "yes", "on", "enabled"}
    )
    incremental_execution: str = field(
        default_factory=lambda: os.getenv("DF_PROCESSING_SDK_INCREMENTAL_EXECUTION", "off").strip().lower()
        or "off"
    )
    incremental_step_repairs: int = field(
        default_factory=lambda: int(os.getenv("DF_PROCESSING_SDK_INCREMENTAL_STEP_REPAIRS", "2"))
    )
    incremental_fast_steps: bool = field(
        default_factory=lambda: os.getenv("DF_PROCESSING_SDK_INCREMENTAL_FAST_STEPS", "1")
        not in {"0", "false", "False", "no", "off"}
    )
    # LATENCY OPTIMIZATION: physical-stage fusion is independently switchable
    # for clean A/B tests while the public logical plan remains unchanged.
    incremental_fusion: bool = field(
        default_factory=lambda: os.getenv("DF_PROCESSING_SDK_INCREMENTAL_FUSION", "1")
        not in {"0", "false", "False", "no", "off"}
    )
    incremental_max_fused_nodes: int = field(
        default_factory=lambda: int(os.getenv("DF_PROCESSING_SDK_INCREMENTAL_MAX_FUSED_NODES", "3"))
    )
    # Core R1 selects its single model surface by default.  ``legacy`` and
    # ``unified`` remain explicit compatibility choices for offline A/B tests;
    # they are never silently mixed with core tool registrations.
    tool_surface: str = field(
        default_factory=lambda: os.getenv("DF_PROCESSING_SDK_TOOL_SURFACE", "core").strip().lower() or "core"
    )

    def __post_init__(self) -> None:
        self.public_finalizer_mode = normalize_public_finalizer_mode(self.public_finalizer_mode)
        if self.tool_surface not in {"core", "unified", "legacy"}:
            raise ValueError("tool_surface must be core, unified, or legacy")
        if self.provider_protocol not in {"claude_agent_sdk", "openai_chat", "anthropic_messages_direct"}:
            raise ValueError("Unsupported processing provider_protocol")
        if not 1 <= self.chat_max_output_tokens <= 65536:
            raise ValueError("chat_max_output_tokens must be in 1..65536")
        if not 0 <= self.chat_temperature <= 2:
            raise ValueError("chat_temperature must be in 0..2")

    def sdk_env(self) -> dict[str, str]:
        # Disable the CLI's non-essential traffic (telemetry / config probes);
        # those bypass ANTHROPIC_BASE_URL and hit anthropic.com directly,
        # causing 401s + multi-minute hangs against a custom endpoint/proxy.
        env: dict[str, str] = claude_sdk_env()
        if self.api_key:
            env["ANTHROPIC_API_KEY"] = self.api_key
            if os.getenv("DF_PROCESSING_SDK_SET_AUTH_TOKEN", "0") in {"1", "true", "True", "yes"}:
                env["ANTHROPIC_AUTH_TOKEN"] = self.api_key
        if self.base_url:
            # Claude Code speaks Anthropic Messages only. Raw OpenAI-style
            # endpoints (e.g. .../v1) must go through the bundled local protocol
            # bridge, exactly like the router path in core.config; previously
            # the CLI hit the OpenAI endpoint with Anthropic wire format and
            # gateways answered with in-band error text.
            env["ANTHROPIC_BASE_URL"] = claude_base_url_for(
                self.base_url, start_proxy=True
            )
            # The raw endpoint stays available for chat-protocol providers
            # (model_router), which speak OpenAI/Anthropic wire formats directly.
            env["DF_PROCESSING_PROVIDER_BASE_URL"] = self.base_url
        if self.prompt_cache_key:
            env["PROMPT_CACHE_KEY"] = self.prompt_cache_key
        env["DF_PROCESSING_SDK_TOOL_SURFACE"] = self.tool_surface
        return env
