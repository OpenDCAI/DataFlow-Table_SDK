"""Shared API credential helpers used by all three SDK modules.

Credentials are read from environment variables. Set before importing tableflow:

    export DF_API_KEY="<key>"
    export DF_API_URL="<endpoint>"

or create a gitignored ``config.local.py`` at the repo root that sets os.environ
directly. The package also loads the tracked root ``config.py`` template, but it
should not contain private credentials.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from urllib.parse import urlparse


DEFAULT_LOCAL_CLAUDE_PROXY_URL = "http://127.0.0.1:18080"

#: The canonical default model used everywhere in the project unless overridden.
DEFAULT_MODEL = "claude-sonnet-4-6"


def get_model() -> str:
    """Resolve the unified model name from a single source of truth.

    Priority (first non-empty wins):
    1. ``DF_MODEL`` — the single recommended entry point for users
    2. ``DF_PROCESSING_SDK_MODEL`` / ``EXTRACTION_SDK_MODEL`` / ``INSIGHT_SDK_MODEL``
       — legacy per-stage overrides (still respected for backwards compat)
    3. ``DF_ROUTER_MODEL`` — router-specific override
    4. ``DEFAULT_MODEL`` — the hard-coded fallback

    Set ``DF_MODEL`` in the shell or in ``config.local.py`` to change the model
    for the entire project in one place.
    """
    for name in ("DF_MODEL",):
        value = (os.getenv(name) or "").strip()
        if value:
            return value
    for name in (
        "DF_PROCESSING_SDK_MODEL",
        "EXTRACTION_SDK_MODEL",
        "INSIGHT_SDK_MODEL",
    ):
        value = (os.getenv(name) or "").strip()
        if value:
            return value
    value = (os.getenv("DF_ROUTER_MODEL") or "").strip()
    if value:
        return value
    return DEFAULT_MODEL


# Credential resolution order shared by every stage (router / processing /
# analysis / extraction). DF_LAB_* was historically processing-only; it now
# wins everywhere so lab evaluations do not need per-stage overrides.
_API_KEY_ENV_ORDER = (
    "DF_LAB_API_KEY",
    "DF_API_KEY",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "TABLEFLOW_CLAUDE_AUTH_TOKEN",
    "OPENAI_API_KEY",
    "IKUN_CLAUDE_KEY",
    "ikun",
    "IKUN",
)
_BASE_URL_ENV_ORDER = (
    "DF_LAB_API_URL",
    "DF_API_URL",
    "ANTHROPIC_BASE_URL",
    "TABLEFLOW_CLAUDE_ANTHROPIC_BASE_URL",
    "OPENAI_BASE_URL",
    "IKUN_BASE_URL",
)
_API_KEY_FILE_FIELDS = (
    "DF_LAB_API_KEY",
    "DF_API_KEY",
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


def _api_key_from_file() -> str:
    """Fall back to a key file (raw or JSON) when no env var is set."""
    configured = os.getenv("DF_API_KEY_FILE", "").strip()
    if configured:
        value = _api_key_from_path(Path(configured).expanduser())
        if value:
            return value
    if os.getenv("DF_USE_CODEX_AUTH", "0") in {"1", "true", "True", "yes"} or os.getenv(
        "DF_PROCESSING_SDK_USE_CODEX_AUTH", "0"
    ) in {"1", "true", "True", "yes"}:
        return _api_key_from_path(Path.home() / ".codex" / "auth.json")
    return ""


def get_api_key() -> str:
    """Resolve API key from DataFlow, Anthropic, OpenAI, or local Ikun aliases."""
    direct = _env_first(*_API_KEY_ENV_ORDER)
    if direct:
        return direct
    return _api_key_from_file()


def get_base_url() -> str:
    """Resolve base URL from DataFlow, Anthropic, OpenAI, or local Ikun aliases."""
    configured = _env_first(*_BASE_URL_ENV_ORDER)
    if configured:
        return configured
    if os.getenv("IKUN_CLAUDE_KEY") or os.getenv("ikun") or os.getenv("IKUN"):
        return "https://api.ikuncode.cc"
    return ""


def _looks_anthropic_compatible(url: str) -> bool:
    """Best-effort guard before passing a URL to Claude Agent SDK.

    Claude Agent SDK / Claude Code speaks Anthropic's Messages API. Raw
    OpenAI-compatible endpoints such as ``.../v1`` or BigModel's
    ``/api/paas/v4`` are not valid ``ANTHROPIC_BASE_URL`` values unless a
    separate proxy/model override translates the protocol. Localhost URLs are
    treated as compatible because this project commonly runs a local
    Anthropic-to-OpenAI proxy during development.
    """
    lowered = (url or "").strip().lower()
    if not lowered:
        return False
    mode = (
        os.getenv("DF_API_PROTOCOL")
        or os.getenv("DF_API_COMPAT")
        or os.getenv("DF_API_URL_MODE")
        or ""
    ).strip().lower()
    if mode in {"anthropic", "anthropic-compatible", "claude"}:
        return True
    if mode in {"openai", "openai-compatible"}:
        return False
    hostname = (urlparse(lowered).hostname or "").lower()
    return (
        "anthropic" in lowered
        or "/api/anthropic" in lowered
        or hostname == "ikuncode.cc"
        or hostname.endswith(".ikuncode.cc")
        or "127.0.0.1" in lowered
        or "localhost" in lowered
    )


def _looks_openai_compatible(url: str) -> bool:
    """Return whether a configured DF URL looks like a raw OpenAI endpoint."""
    lowered = (url or "").strip().lower()
    if not lowered:
        return False
    mode = (
        os.getenv("DF_API_PROTOCOL")
        or os.getenv("DF_API_COMPAT")
        or os.getenv("DF_API_URL_MODE")
        or ""
    ).strip().lower()
    if mode in {"openai", "openai-compatible"}:
        return True
    if mode in {"anthropic", "anthropic-compatible", "claude"}:
        return False
    if _looks_anthropic_compatible(lowered):
        return False
    path = (urlparse(lowered).path or "").rstrip("/")
    return path.endswith("/v1") or "/api/paas/v4" in path


def get_openai_proxy_target_url() -> str:
    """Return a raw OpenAI-compatible DF endpoint that needs translation."""
    df_url = (os.getenv("DF_API_URL") or "").strip()
    return df_url if _looks_openai_compatible(df_url) else ""


def claude_base_url_for(base_url: str, *, start_proxy: bool = False) -> str:
    """Map a raw provider endpoint onto a Claude SDK-compatible base URL.

    Anthropic-compatible URLs (including localhost) pass through untouched.
    Raw OpenAI-style endpoints (``.../v1`` and friends) are routed through the
    bundled local Anthropic-to-OpenAI protocol bridge because Claude Code only
    speaks Anthropic Messages; ``start_proxy=True`` also brings the bridge up
    in-process. Unknown URL shapes are passed through unchanged so custom
    gateways that self-describe keep working.
    """
    url = (base_url or "").strip()
    if not url:
        return ""
    if _looks_anthropic_compatible(url):
        return url
    if _looks_openai_compatible(url):
        if start_proxy:
            from tableflow.core.openai_anthropic_proxy import (
                ensure_local_proxy_running,
            )

            ensure_local_proxy_running()
        return (
            os.getenv("TABLEFLOW_LOCAL_CLAUDE_PROXY_URL")
            or DEFAULT_LOCAL_CLAUDE_PROXY_URL
        )
    return url


def get_claude_base_url() -> str:
    """Resolve a Claude SDK-compatible base URL, if one is configured."""
    explicit = os.getenv("ANTHROPIC_BASE_URL")
    if explicit:
        return explicit
    configured_url = get_base_url()
    if configured_url and _looks_anthropic_compatible(configured_url):
        return configured_url
    if get_openai_proxy_target_url():
        # Claude Code only speaks Anthropic Messages. Route raw OpenAI-style
        # DF endpoints through the bundled local protocol bridge.
        return (
            os.getenv("TABLEFLOW_LOCAL_CLAUDE_PROXY_URL")
            or DEFAULT_LOCAL_CLAUDE_PROXY_URL
        )
    return ""


def anthropic_credential_env() -> dict[str, str]:
    """Return Claude Agent SDK-compatible credential env vars.

    The public project docs use DF_API_* as the stable DataFlow-facing names,
    while Claude Agent SDK consumes ANTHROPIC_* names. This bridges the two
    without requiring callers to export both sets.
    """
    env: dict[str, str] = {}
    api_key = get_api_key()
    base_url = get_claude_base_url()
    if api_key:
        env["ANTHROPIC_API_KEY"] = api_key
        env["ANTHROPIC_AUTH_TOKEN"] = api_key
    if base_url:
        env["ANTHROPIC_BASE_URL"] = base_url
    return env


def apply_credential_aliases() -> None:
    """Populate ANTHROPIC_* aliases from the resolved credential config."""
    os.environ.update(anthropic_credential_env())


def find_claude_settings_path(prefix: str | None = None) -> str | None:
    """Find a Claude Code settings file for SDK calls.

    The shared ``DF_CLAUDE_SETTINGS`` / ``TABLEFLOW_CLAUDE_SETTINGS`` knobs are
    intentionally stage-neutral. A stage may also pass a prefix, e.g.
    ``ROUTER`` or ``ANALYSIS``, to honor ``DF_ROUTER_SETTINGS`` first.
    """
    env_names: list[str] = []
    if prefix:
        normalized = prefix.strip().upper()
        if normalized:
            env_names.extend(
                [
                    f"DF_{normalized}_SETTINGS",
                    f"TABLEFLOW_{normalized}_SETTINGS",
                ]
            )
    env_names.extend(
        [
            "DF_CLAUDE_SETTINGS",
            "TABLEFLOW_CLAUDE_SETTINGS",
            "CLAUDE_CODE_SETTINGS",
        ]
    )
    for name in env_names:
        value = (os.getenv(name) or "").strip()
        if value and Path(value).exists():
            return value
    for candidate in ("_claude_settings.local.json", ".claude/settings.local.json"):
        path = Path(candidate)
        if path.exists():
            return str(path)
    return None


def claude_setting_sources(prefix: str | None = None) -> list[str] | None:
    """Resolve Claude Code setting sources.

    By default this returns ``None`` so Claude Code can use normal user/project
    settings. Set ``DF_<PREFIX>_SETTING_SOURCES=none`` or
    ``DF_CLAUDE_SETTING_SOURCES=none`` for isolated benchmark runs.
    """
    names: list[str] = []
    if prefix:
        normalized = prefix.strip().upper()
        if normalized:
            names.append(f"DF_{normalized}_SETTING_SOURCES")
    names.append("DF_CLAUDE_SETTING_SOURCES")
    raw = ""
    for name in names:
        raw = (os.getenv(name) or "").strip()
        if raw:
            break
    if not raw:
        return None
    if raw.lower() in {"none", "off", "empty", "isolated"}:
        return []
    return [item.strip() for item in raw.split(",") if item.strip()]


def claude_sdk_env(extra_env: dict[str, str] | None = None) -> dict[str, str]:
    """Build env vars for Claude Agent SDK subprocesses."""
    env = {
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        **anthropic_credential_env(),
    }
    # Credential precedence is resolved once by get_api_key/get_claude_base_url.
    # Do not overwrite the resulting DF_API_* aliases with stale ANTHROPIC_*
    # values that may still exist in the parent shell.
    for key in (
        "ANTHROPIC_CUSTOM_HEADERS",
        "CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS",
        "CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY",
    ):
        value = os.getenv(key)
        if value:
            env[key] = value
    if extra_env:
        env.update({k: v for k, v in extra_env.items() if v is not None})
    return env
