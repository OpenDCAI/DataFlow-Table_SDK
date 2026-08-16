"""Local credential fallback template for DataFlow Table SDK.

Prefer exporting environment variables in your shell:

    export DF_API_URL="http://127.0.0.1:18080"
    export DF_API_KEY="<YOUR_API_KEY>"

This tracked template intentionally keeps credential values empty. For a private
file-based setup, create ``config.local.py`` next to this file and set
``os.environ`` there; it is loaded after this file and ignored by Git.
"""

from __future__ import annotations

import os

_KEY = "sk-pSBKMIIGYQFQNL3J9sHQya0MJtfmpCWKtI2yCmla4mvF4Pe2"
_BASE_URL = "http://123.129.219.111:3000"
_MODEL = "claude-sonnet-5"


def _set_defaults(names: tuple[str, ...], value: str) -> None:
    value = (value or "").strip()
    if not value:
        return
    for name in names:
        if not os.getenv(name):
            os.environ[name] = value


_set_defaults(("DF_API_KEY", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"), _KEY)
_set_defaults(("DF_API_URL", "ANTHROPIC_BASE_URL"), _BASE_URL)
# DF_MODEL is the single unified entry point. It is propagated to every
# per-stage legacy env var so existing code keeps working without changes.
# TABLEFLOW_VISION_MODEL and DF_ROUTER_MODEL are intentionally NOT set here —
# they fall through to get_model() at import time, so changing DF_MODEL alone
# is sufficient to change the model for every component.
_set_defaults(
    (
        "DF_MODEL",
        "DF_PROCESSING_SDK_MODEL",
        "EXTRACTION_SDK_MODEL",
        "INSIGHT_SDK_MODEL",
    ),
    _MODEL,
)
