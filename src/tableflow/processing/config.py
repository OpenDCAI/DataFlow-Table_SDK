from __future__ import annotations

import os
import json
from dataclasses import dataclass, field
from pathlib import Path

from tableflow.core.config import (
    claude_sdk_env,
    get_model as _get_model,
)


API_KEY_ENV_ORDER = (
    "DF_LAB_API_KEY",
    "DF_API_KEY",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "OPENAI_API_KEY",
)
BASE_URL_ENV_ORDER = ("DF_LAB_API_URL", "DF_API_URL", "ANTHROPIC_BASE_URL", "OPENAI_BASE_URL")
_API_KEY_FILE_FIELDS = (
    "DF_LAB_API_KEY",
    "DF_API_KEY",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "OPENAI_API_KEY",
    "api_key",
    "key",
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


def _env_first(*names: str) -> str:
    for name in names:
        value = os.getenv(name)
        if value:
            return value
    return ""


def resolve_public_finalizer_mode() -> str:
    return normalize_public_finalizer_mode(
        os.getenv("DF_PROCESSING_SDK_PUBLIC_FINALIZER_MODE", "contract_only")
    )


def resolve_api_key() -> str:
    direct = _env_first(*API_KEY_ENV_ORDER)
    if direct:
        return direct
    return _api_key_from_file()


def resolve_base_url() -> str:
    return _env_first(*BASE_URL_ENV_ORDER)


def _api_key_from_file() -> str:
    configured = os.getenv("DF_API_KEY_FILE", "").strip()
    if configured:
        value = _api_key_from_path(Path(configured).expanduser())
        if value:
            return value
    if _use_codex_auth():
        return _api_key_from_path(Path.home() / ".codex" / "auth.json")
    return ""


def _api_key_from_path(path: Path) -> str:
    try:
        raw = path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    if not raw:
        return ""
    if raw.startswith("{"):
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return ""
        if not isinstance(data, dict):
            return ""
        for key in _API_KEY_FILE_FIELDS:
            value = data.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return ""
    return raw.splitlines()[0].strip()


def _use_codex_auth() -> bool:
    return os.getenv("DF_PROCESSING_SDK_USE_CODEX_AUTH", "0") in {"1", "true", "True", "yes"}


@dataclass
class ProcessingClaudeSDKConfig:
    model_name: str = field(default_factory=_get_model)
    fallback_model: str | None = field(default_factory=lambda: os.getenv("DF_PROCESSING_SDK_FALLBACK_MODEL") or None)
    analysis_model: str = field(
        default_factory=lambda: os.getenv("DF_PROCESSING_SDK_ANALYSIS_MODEL") or _get_model()
    )
    fast_model: str = field(
        default_factory=lambda: os.getenv("DF_PROCESSING_SDK_FAST_MODEL") or _get_model()
    )
    node_model_routing: bool = field(
        default_factory=lambda: os.getenv("DF_PROCESSING_SDK_NODE_MODEL_ROUTING", "1")
        not in {"0", "false", "False", "no", "off"}
    )
    api_key: str = field(default_factory=resolve_api_key)
    base_url: str = field(default_factory=resolve_base_url)
    output_root: Path = field(default_factory=lambda: Path(os.getenv("DF_PROCESSING_SDK_RUN_ROOT", "runs")))
    max_turns: int = field(default_factory=lambda: int(os.getenv("DF_PROCESSING_SDK_MAX_TURNS", "24")))
    subagent_max_turns: int = field(default_factory=lambda: int(os.getenv("DF_PROCESSING_SDK_SUBAGENT_MAX_TURNS", "10")))
    repair_rounds: int = field(default_factory=lambda: int(os.getenv("DF_PROCESSING_SDK_REPAIR_ROUNDS", "1")))
    execution_timeout_sec: int = field(default_factory=lambda: int(os.getenv("DF_PROCESSING_SDK_EXEC_TIMEOUT_SEC", "600")))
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
        default_factory=lambda: os.getenv("DF_PROCESSING_SDK_EXPLICIT_SUBAGENT_PREPASS", "1")
        not in {"0", "false", "False", "no"}
    )
    incremental_execution: str = field(
        default_factory=lambda: os.getenv("DF_PROCESSING_SDK_INCREMENTAL_EXECUTION", "auto").strip().lower()
        or "auto"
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

    def __post_init__(self) -> None:
        self.public_finalizer_mode = normalize_public_finalizer_mode(self.public_finalizer_mode)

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
            env["ANTHROPIC_BASE_URL"] = self.base_url
        if self.prompt_cache_key:
            env["PROMPT_CACHE_KEY"] = self.prompt_cache_key
        return env
