from __future__ import annotations

import os
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from tableflow.core.config import (
    get_api_key as _get_api_key,
    get_claude_base_url as _get_claude_base_url,
    get_model as _get_model,
)


API_KEY_ENV_ORDER = (
    "DF_API_KEY",
    "DF_LAB_API_KEY",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "OPENAI_API_KEY",
)
BASE_URL_ENV_ORDER = ("DF_API_URL", "DF_LAB_API_URL", "ANTHROPIC_BASE_URL", "OPENAI_BASE_URL")
_API_KEY_FILE_FIELDS = (
    "DF_API_KEY",
    "DF_LAB_API_KEY",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "OPENAI_API_KEY",
    "api_key",
    "key",
)


def _env_first(*names: str) -> str:
    for name in names:
        value = os.getenv(name)
        if value:
            return value
    return ""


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


def _credit_rates() -> tuple[float, ...]:
    raw = os.getenv('DF_PROCESSING_CREDIT_RATES', '').strip()
    if not raw:
        return ()  # Paid preflight requires an explicit tariff; never guess by model name.
    try:
        values = json.loads(raw)
        if not isinstance(values, list) or len(values) != 4 or any(type(v) not in (int, float) for v in values):
            raise ValueError
        return tuple(float(v) for v in values)
    except (ValueError, TypeError):
        raise ValueError('DF_PROCESSING_CREDIT_RATES requires four numeric rates: input/output/cache-read/cache-write per million tokens') from None


@dataclass
class ProcessingClaudeSDKConfig:
    """Workspace execution, provider and accounting policy; no alternate controller."""
    swe_provider_protocol: str = field(default_factory=_workspace_protocol)
    swe_allow_paid: bool = field(default_factory=lambda: _operator_bool('DF_PROCESSING_ALLOW_PAID'))
    swe_max_calls: int = 50
    swe_max_input_tokens: int = 200_000
    swe_max_total_credits: float = field(default_factory=lambda: float(os.getenv('DF_PROCESSING_MAX_TOTAL_CREDITS', '0')))
    swe_credit_limit_enabled: bool = True
    swe_budget_ledger: Path | None = field(default_factory=lambda: (
        Path(os.environ['DF_PROCESSING_BUDGET_LEDGER']) if os.getenv('DF_PROCESSING_BUDGET_LEDGER') else None
    ))
    swe_credit_rates: tuple[float, ...] = field(default_factory=_credit_rates)
    swe_offline_actions: list[dict[str, Any]] | None = None
    swe_native_excel: bool = True
    swe_precise_queries: bool = field(default_factory=_precise_queries_enabled)
    swe_label_locator: bool = field(default_factory=lambda: _operator_bool('DF_PROCESSING_LABEL_LOCATOR'))
    swe_named_scripts: bool = field(default_factory=lambda: _operator_bool('DF_PROCESSING_NAMED_SCRIPTS'))
    swe_formula_patterns: bool = field(default_factory=lambda: _operator_bool('DF_PROCESSING_FORMULA_PATTERNS', True))
    swe_network_attempts: int = 3
    swe_retry_min_seconds: float = 60.0
    swe_retry_max_seconds: float = 120.0
    swe_recover_submission: bool = True
    swe_resume_from: Path | None = None
    # Optional observer for per-tool workspace activity: called as
    # listener(tool_name, seconds, result) after every dispatched tool.
    # Pure observation for progress UIs — it must never raise (the caller
    # guards it) and has no effect on execution, accounting, or results.
    tool_listener: Any | None = None
    model_name: str = field(default_factory=_get_model)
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
    api_key: str = field(default_factory=resolve_api_key)
    base_url: str = field(default_factory=resolve_base_url)
    output_root: Path = field(default_factory=lambda: Path(os.getenv("DF_PROCESSING_SDK_RUN_ROOT", "runs")))
    execution_timeout_sec: int = field(default_factory=lambda: _env_int("DF_PROCESSING_SDK_EXEC_TIMEOUT_SEC", "600"))
    task_total_timeout_sec: int = field(
        default_factory=lambda: _env_int(
            "DF_PROCESSING_SDK_TASK_TOTAL_TIMEOUT_SEC",
            "0",
        )
    )

    def __post_init__(self) -> None:
        # Reject an obsolete route selection rather than silently run a different agent.
        if os.getenv('DF_PROCESSING_CONTROLLER', 'swe') != 'swe':
            raise ValueError('DF_PROCESSING_CONTROLLER is obsolete; only the workspace controller is available')
        if type(self.swe_max_input_tokens) is not int or self.swe_max_input_tokens < 1:
            raise ValueError('swe_max_input_tokens must be a positive integer')
        if self.swe_provider_protocol not in {'openai_chat', 'openai_responses', 'anthropic_messages'}:
            raise ValueError('Unsupported swe_provider_protocol')
        if self.chat_max_output_tokens is None:
            self.chat_max_output_tokens = 64000 if self.swe_provider_protocol == 'openai_responses' else 16000
        if type(self.chat_max_output_tokens) is not int or self.chat_max_output_tokens < 1:
            raise ValueError('chat_max_output_tokens must be a positive integer')
        if not 0 <= self.chat_temperature <= 2:
            raise ValueError('chat_temperature must be in 0..2')
