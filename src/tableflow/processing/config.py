from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from tableflow.core.config import (
    claude_sdk_env,
    get_api_key as _get_api_key,
    get_claude_base_url as _get_claude_base_url,
)


@dataclass
class ProcessingClaudeSDKConfig:
    model_name: str = field(
        default_factory=lambda: os.getenv("DF_PROCESSING_SDK_MODEL", "claude-sonnet-4-6")
    )
    fallback_model: str | None = field(default_factory=lambda: os.getenv("DF_PROCESSING_SDK_FALLBACK_MODEL") or None)
    api_key: str = field(default_factory=_get_api_key)
    base_url: str = field(default_factory=_get_claude_base_url)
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

    def sdk_env(self) -> dict[str, str]:
        # Disable the CLI's non-essential traffic (telemetry / config probes);
        # those bypass ANTHROPIC_BASE_URL and hit anthropic.com directly,
        # causing 401s + multi-minute hangs against a custom endpoint/proxy.
        env: dict[str, str] = claude_sdk_env()
        if self.api_key:
            env["ANTHROPIC_API_KEY"] = self.api_key
            env["ANTHROPIC_AUTH_TOKEN"] = self.api_key
        if self.base_url:
            env["ANTHROPIC_BASE_URL"] = self.base_url
        if self.prompt_cache_key:
            env["PROMPT_CACHE_KEY"] = self.prompt_cache_key
        return env
