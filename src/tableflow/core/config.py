"""Shared API credential helpers used by all three SDK modules.

Credentials are read from environment variables. Set before importing tableflow:

    export DF_API_KEY="<key>"
    export DF_API_URL="<endpoint>"

or create a gitignored ``config.py`` at the repo root that sets os.environ directly.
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
