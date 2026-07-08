"""Shared API credential helpers used by all three SDK modules.

Credentials are read from environment variables. Set before importing tableflow:

    export DF_API_KEY="<key>"
    export DF_API_URL="<endpoint>"

or create a gitignored ``config.local.py`` at the repo root that sets os.environ
directly. The package also loads the tracked root ``config.py`` template, but it
should not contain private credentials.
"""

from __future__ import annotations

import os
from pathlib import Path


def get_api_key() -> str:
    """Resolve API key: DF_API_KEY > ANTHROPIC_API_KEY > ANTHROPIC_AUTH_TOKEN"""
    for var in ("DF_API_KEY", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
        value = os.getenv(var)
        if value:
            return value
    return ""


def get_base_url() -> str:
    """Resolve base URL: DF_API_URL > ANTHROPIC_BASE_URL"""
    for var in ("DF_API_URL", "ANTHROPIC_BASE_URL"):
        value = os.getenv(var)
        if value:
            return value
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
    return (
        "anthropic" in lowered
        or "/api/anthropic" in lowered
        or "127.0.0.1" in lowered
        or "localhost" in lowered
    )


def get_claude_base_url() -> str:
    """Resolve a Claude SDK-compatible base URL, if one is configured."""
    explicit = os.getenv("ANTHROPIC_BASE_URL")
    if explicit:
        return explicit
    df_url = os.getenv("DF_API_URL", "")
    if df_url and _looks_anthropic_compatible(df_url):
        return df_url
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
    for key in (
        "ANTHROPIC_BASE_URL",
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_API_KEY",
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
