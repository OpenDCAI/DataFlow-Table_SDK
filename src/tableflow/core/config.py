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


def anthropic_credential_env() -> dict[str, str]:
    """Return Claude Agent SDK-compatible credential env vars.

    The public project docs use DF_API_* as the stable DataFlow-facing names,
    while Claude Agent SDK consumes ANTHROPIC_* names. This bridges the two
    without requiring callers to export both sets.
    """
    env: dict[str, str] = {}
    api_key = get_api_key()
    base_url = get_base_url()
    if api_key:
        env["ANTHROPIC_API_KEY"] = api_key
        env["ANTHROPIC_AUTH_TOKEN"] = api_key
    if base_url:
        env["ANTHROPIC_BASE_URL"] = base_url
    return env


def apply_credential_aliases() -> None:
    """Populate ANTHROPIC_* aliases from the resolved credential config."""
    os.environ.update(anthropic_credential_env())
