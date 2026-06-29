"""Local credentials — gitignored, never committed.

Sets the API key and base URL the SDK reads. The endpoint speaks the native
Anthropic protocol (``/v1/messages``), so no proxy is needed. Imported
automatically by tableflow/__init__.py.
"""

import os

_KEY = ""
_BASE_URL = ""   # native Anthropic-protocol endpoint
_MODEL = "claude-sonnet-4-6"

for _k in ("DF_API_KEY", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
    os.environ[_k] = _KEY
for _k in ("DF_API_URL", "ANTHROPIC_BASE_URL"):
    os.environ[_k] = _BASE_URL
for _k in ("DF_PROCESSING_SDK_MODEL", "EXTRACTION_SDK_MODEL", "INSIGHT_SDK_MODEL"):
    os.environ[_k] = _MODEL
