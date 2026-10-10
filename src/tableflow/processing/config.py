from __future__ import annotations

import os
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from tableflow.core.config import (
    claude_sdk_env,
    get_api_key as _get_api_key,
    get_claude_base_url as _get_claude_base_url,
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


def resolve_api_key() -> str:
    direct = _env_first(*API_KEY_ENV_ORDER)
    if direct:
        return direct
    return _api_key_from_file() or _get_api_key()


def resolve_api_key_source() -> str:
    for name in API_KEY_ENV_ORDER:
        if os.getenv(name):
            return name
    if os.getenv("DF_API_KEY_FILE") and _api_key_from_path(Path(os.getenv("DF_API_KEY_FILE", ""))):
        return "DF_API_KEY_FILE"
    if _use_codex_auth() and _api_key_from_path(Path.home() / ".codex" / "auth.json"):
        return "DF_PROCESSING_SDK_USE_CODEX_AUTH"
    return ""


def api_key_source_diagnostics() -> list[dict[str, Any]]:
    """Return secret-free diagnostics for provider key discovery."""
    diagnostics: list[dict[str, Any]] = []
    for name in API_KEY_ENV_ORDER:
        diagnostics.append(
            {
                "source": name,
                "kind": "env",
                "status": "present" if bool(os.getenv(name)) else "absent",
            }
        )

    configured_key_file = os.getenv("DF_API_KEY_FILE", "").strip()
    diagnostics.append(
        {
            "source": "DF_API_KEY_FILE",
            "kind": "file",
            "path_configured": bool(configured_key_file),
            **(
                _api_key_path_diagnostic(Path(configured_key_file).expanduser())
                if configured_key_file
                else {"status": "not_configured"}
            ),
        }
    )

    codex_auth_path = Path.home() / ".codex" / "auth.json"
    codex_enabled = _use_codex_auth()
    diagnostics.append(
        {
            "source": "DF_PROCESSING_SDK_USE_CODEX_AUTH",
            "kind": "codex_auth",
            "enabled": codex_enabled,
            **(_api_key_path_diagnostic(codex_auth_path) if codex_enabled else {"status": "disabled"}),
        }
    )
    return diagnostics


def resolve_base_url() -> str:
    return _env_first(*BASE_URL_ENV_ORDER) or _get_claude_base_url()


def resolve_base_url_source() -> str:
    for name in BASE_URL_ENV_ORDER:
        if os.getenv(name):
            return name
    return ""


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


def _api_key_path_diagnostic(path: Path) -> dict[str, Any]:
    try:
        raw = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return {"status": "missing"}
    except OSError:
        return {"status": "unreadable"}
    if not raw:
        return {"status": "empty"}
    if not raw.startswith("{"):
        return {"status": "usable_plain_text"}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return {"status": "invalid_json"}
    if not isinstance(data, dict):
        return {"status": "json_not_object"}

    field_status: dict[str, str] = {}
    for key in _API_KEY_FILE_FIELDS:
        if key not in data:
            continue
        value = data.get(key)
        if isinstance(value, str):
            field_status[key] = "usable" if value.strip() else "present_empty_string"
        elif value is None:
            field_status[key] = "present_null"
        else:
            field_status[key] = "present_non_string"
        if field_status[key] == "usable":
            return {"status": "usable_json_field", "field_status": field_status}
    return {
        "status": "no_usable_api_key_field" if field_status else "no_supported_api_key_field",
        "field_status": field_status,
        "top_level_fields": sorted(str(key) for key in data.keys()),
    }


def _use_codex_auth() -> bool:
    return os.getenv("DF_PROCESSING_SDK_USE_CODEX_AUTH", "0") in {"1", "true", "True", "yes"}


def _env_int(name: str, default: str) -> int:
    """Retain int() semantics, but identify the invalid setting without echoing it."""
    try:
        return int(os.getenv(name, default))
    except ValueError:
        raise ValueError(f"{name} must be an integer") from None


def _precise_queries_enabled() -> bool:
    value = os.getenv('DF_PROCESSING_PRECISE_QUERIES', '0').strip().lower()
    if value not in {'0', '1', 'false', 'true'}:
        raise ValueError('DF_PROCESSING_PRECISE_QUERIES must be 0/1 or false/true')
    return value in {'1', 'true'}


def _operator_bool(name: str, default: bool = False) -> bool:
    value = os.getenv(name, '1' if default else '0').strip().lower()
    if value not in {'0', '1', 'false', 'true'}:
        raise ValueError(name + ' must be 0/1 or false/true')
    return value in {'1', 'true'}


def _workspace_protocol() -> str:
    # The unified router/Web speaks Messages by default. An operator can select
    # another Processing transport explicitly, without changing other routes.
    return os.getenv('DF_PROCESSING_SWE_PROVIDER_PROTOCOL', 'anthropic_messages').strip().lower()


@dataclass
class ProcessingClaudeSDKConfig:
    processing_controller: str = field(default_factory=lambda: os.getenv('DF_PROCESSING_CONTROLLER', 'swe'))
    swe_provider_protocol: str = field(default_factory=_workspace_protocol)
    swe_allow_paid: bool = field(default_factory=lambda: _operator_bool('DF_PROCESSING_ALLOW_PAID'))
    swe_max_calls: int = 50
    swe_max_total_credits: float = field(default_factory=lambda: float(os.getenv('DF_PROCESSING_MAX_TOTAL_CREDITS', '0')))
    # Explicit operator opt-out; accounting and unknown reservations still persist.
    swe_credit_limit_enabled: bool = True
    swe_budget_ledger: Path | None = field(default_factory=lambda: (
        Path(os.environ['DF_PROCESSING_BUDGET_LEDGER']) if os.getenv('DF_PROCESSING_BUDGET_LEDGER') else None
    ))
    swe_credit_rates: tuple[float, float, float, float] = (1.2, 7.2, 0.12, 1.5)
    swe_offline_actions: list[dict[str, Any]] | None = None
    # This deployment permits host Excel, but starts it only for explicit native
    # requests. Missing Excel does not disable ordinary Python.
    swe_native_excel: bool = True
    swe_precise_queries: bool = field(default_factory=_precise_queries_enabled)
    swe_network_attempts: int = 3
    swe_retry_min_seconds: float = 60.0
    swe_retry_max_seconds: float = 120.0
    # Caller opt-in: seal existing validated files after a resource/network stop.
    # Never infer business correctness or override input/cleanup failures.
    swe_recover_submission: bool = False
    # Operator-only continuation of a stopped run, not a model tool argument.
    swe_resume_from: Path | None = None
    model_name: str = field(default_factory=_get_model)
    provider_protocol: str = field(default_factory=lambda: os.getenv(
        "DF_PROCESSING_SDK_PROVIDER_PROTOCOL", "claude_agent_sdk",
    ).strip().lower())
    # None means protocol default; an explicitly supplied/env limit is retained.
    chat_max_output_tokens: int | None = field(default_factory=lambda: (
        _env_int("DF_PROCESSING_SDK_CHAT_MAX_OUTPUT_TOKENS", "16000")
        if os.getenv("DF_PROCESSING_SDK_CHAT_MAX_OUTPUT_TOKENS") is not None else None
    ))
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
    max_turns: int = field(default_factory=lambda: _env_int("DF_PROCESSING_SDK_MAX_TURNS", "24"))
    subagent_max_turns: int = field(default_factory=lambda: _env_int("DF_PROCESSING_SDK_SUBAGENT_MAX_TURNS", "10"))
    repair_rounds: int = field(default_factory=lambda: _env_int("DF_PROCESSING_SDK_REPAIR_ROUNDS", "1"))
    max_budget_usd: float | None = field(
        default_factory=lambda: _optional_positive_float_env("DF_PROCESSING_SDK_MAX_BUDGET_USD")
    )
    task_budget_tokens: int | None = field(
        default_factory=lambda: _optional_positive_int_env("DF_PROCESSING_SDK_TASK_BUDGET_TOKENS")
    )
    execution_timeout_sec: int = field(default_factory=lambda: _env_int("DF_PROCESSING_SDK_EXEC_TIMEOUT_SEC", "600"))
    # One monotonic deadline shared by preparation, provider turns, repairs and
    # final delivery.  A candidate/script timeout remains a per-operation cap.
    task_total_timeout_sec: int = field(
        default_factory=lambda: _env_int(
            "DF_PROCESSING_SDK_TASK_TOTAL_TIMEOUT_SEC",
            "0",
        )
    )
    thinking_enabled: bool = field(default_factory=lambda: os.getenv("DF_PROCESSING_SDK_THINKING", "1") not in {"0", "false", "False"})
    max_thinking_tokens: int = field(default_factory=lambda: _env_int("DF_PROCESSING_SDK_MAX_THINKING_TOKENS", "4096"))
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
            0, _env_int("DF_PROCESSING_SDK_CANDIDATE_PROBE_MAX", "5")
        )
    )
    candidate_probe_timeout_sec: int = field(
        default_factory=lambda: max(
            1, _env_int("DF_PROCESSING_SDK_CANDIDATE_PROBE_TIMEOUT_SEC", "180")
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
        default_factory=lambda: _env_int("DF_PROCESSING_SDK_COPY_LIMIT_MB", "25")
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
        default_factory=lambda: _env_int("DF_PROCESSING_SDK_BEST_OF_N", "1")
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
        default_factory=lambda: _env_int("DF_PROCESSING_SDK_INCREMENTAL_STEP_REPAIRS", "2")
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
        default_factory=lambda: _env_int("DF_PROCESSING_SDK_INCREMENTAL_MAX_FUSED_NODES", "3")
    )
    # Script-controller surfaces are explicitly selected and are not mixed
    # with the workspace controller's tools or prompt.
    tool_surface: str = field(
        default_factory=lambda: os.getenv("DF_PROCESSING_SDK_TOOL_SURFACE", "core").strip().lower() or "core"
    )

    def __post_init__(self) -> None:
        if self.swe_provider_protocol not in {'openai_chat', 'openai_responses', 'anthropic_messages'}:
            raise ValueError('Unsupported swe_provider_protocol')
        self.public_finalizer_mode = normalize_public_finalizer_mode(self.public_finalizer_mode)
        if self.tool_surface not in {"core", "unified", "legacy"}:
            raise ValueError("tool_surface must be core, unified, or legacy")
        if self.provider_protocol not in {"claude_agent_sdk", "openai_chat", "anthropic_messages_direct"}:
            raise ValueError("Unsupported processing provider_protocol")
        if self.chat_max_output_tokens is None:
            self.chat_max_output_tokens = 64000 if self.swe_provider_protocol == 'openai_responses' else 16000
        if type(self.chat_max_output_tokens) is not int or self.chat_max_output_tokens < 1:
            raise ValueError("chat_max_output_tokens must be a positive integer")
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
            env["ANTHROPIC_BASE_URL"] = self.base_url
        if self.prompt_cache_key:
            env["PROMPT_CACHE_KEY"] = self.prompt_cache_key
        env["DF_PROCESSING_SDK_TOOL_SURFACE"] = self.tool_surface
        return env
