"""Shared vision client used by extraction and analysis.

Uses the native Anthropic API directly (Claude is multimodal, so no separate
OpenAI-protocol vision endpoint is needed). Credentials resolve through the
shared ``core.config`` helpers — the same precedence used by extraction,
processing, and analysis.

Falls back to stub descriptions when no API credentials are configured so the
pipeline still works in offline / unit-test scenarios.

Env vars:
  DF_API_KEY / ANTHROPIC_API_KEY / ANTHROPIC_AUTH_TOKEN — API key (in that order)
  DF_API_URL / ANTHROPIC_BASE_URL                       — API base URL
  TABLEFLOW_VISION_MODEL                                — vision model (default claude-sonnet-4-6)
  TABLEFLOW_VISION_TIMEOUT                              — per-call timeout seconds (default 60)
"""

from __future__ import annotations

import base64
import logging
import mimetypes
import os
from pathlib import Path
from typing import Optional, Tuple

logger = logging.getLogger(__name__)

VISION_MODEL = os.environ.get("TABLEFLOW_VISION_MODEL", "claude-sonnet-4-6")

_SUPPORTED_MEDIA = {"image/png", "image/jpeg", "image/gif", "image/webp"}


def _encode_image(path: str) -> Optional[Tuple[str, str]]:
    """Return (media_type, base64_data) for an image, or None if missing."""
    p = Path(path)
    if not p.exists():
        return None
    mime, _ = mimetypes.guess_type(str(p))
    if mime not in _SUPPORTED_MEDIA:
        # Anthropic accepts png/jpeg/gif/webp; default unknown types to png.
        mime = "image/png"
    data = base64.b64encode(p.read_bytes()).decode("ascii")
    return mime, data


def _client():
    try:
        from anthropic import Anthropic  # type: ignore
    except Exception:  # pragma: no cover
        return None
    # Resolve credentials through the shared core helpers so vision uses the
    # exact same precedence as extraction/processing/analysis
    # (DF_API_KEY > ANTHROPIC_API_KEY > ANTHROPIC_AUTH_TOKEN). Reading env
    # directly here previously inverted that order and could pick a different
    # key than the rest of the SDK.
    from .config import get_api_key, get_base_url

    api_key = get_api_key()
    if not api_key:
        return None
    base_url = get_base_url()
    kwargs: dict = {"api_key": api_key}
    if base_url:
        kwargs["base_url"] = base_url
    # Bound each call and don't retry: the SDK defaults to a long timeout with
    # automatic retries, so a slow/flaky endpoint could otherwise block for
    # minutes. Fail fast and fall back to a stub instead.
    kwargs["timeout"] = float(os.environ.get("TABLEFLOW_VISION_TIMEOUT", "60"))
    kwargs["max_retries"] = 0
    try:
        return Anthropic(**kwargs)
    except Exception as exc:  # pragma: no cover
        logger.warning("Anthropic client init failed: %s", exc)
        return None


def _chat(prompt: str, image: Tuple[str, str], model: str) -> Optional[str]:
    client = _client()
    if client is None:
        return None
    import time

    media_type, data = image
    started = time.monotonic()
    try:
        resp = client.messages.create(
            model=model,
            max_tokens=1024,
            messages=[
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "image",
                            "source": {
                                "type": "base64",
                                "media_type": media_type,
                                "data": data,
                            },
                        },
                        {"type": "text", "text": prompt},
                    ],
                }
            ],
        )
        elapsed = time.monotonic() - started
        logger.info("vision call ok: model=%s, %.1fs", model, elapsed)
        parts = [b.text for b in resp.content if getattr(b, "type", None) == "text"]
        return "".join(parts).strip()
    except Exception as exc:  # pragma: no cover
        elapsed = time.monotonic() - started
        logger.warning("vision call failed after %.1fs: %s", elapsed, exc)
        return None


def describe_image(path: str, model: str = VISION_MODEL) -> str:
    """Return a short Chinese description of the chart/figure."""
    img = _encode_image(path)
    if img is None:
        return f"[image not found] {path}"
    prompt = (
        "用中文给出这张图的简洁说明，覆盖：图表类型、横纵轴含义、关键趋势/极值、"
        "可能的业务含义。如果是表格图片则只回答 'TABLE_IMAGE'。请控制在 200 字以内。"
    )
    out = _chat(prompt, img, model)
    if out:
        return out
    return f"[no vision backend] image at {Path(path).name}"


def classify_image(path: str, model: str = VISION_MODEL) -> str:
    """Return one of: 'table', 'chart', 'other'."""
    img = _encode_image(path)
    if img is None:
        return "other"
    prompt = "Reply with exactly one word: 'table', 'chart', or 'other'."
    out = _chat(prompt, img, model)
    if not out:
        return "other"
    out_l = out.strip().lower()
    for tag in ("table", "chart", "other"):
        if tag in out_l:
            return tag
    return "other"


def extract_image_table_markdown(path: str, model: str = VISION_MODEL) -> str:
    """Extract a tabular image into a GitHub-flavored markdown table."""
    img = _encode_image(path)
    if img is None:
        return ""
    prompt = (
        "Extract the table in this image as GitHub-flavored markdown. "
        "Preserve column order and units. If the image is not a table return an "
        "empty string."
    )
    out = _chat(prompt, img, model)
    return out or ""


def image_metadata(path: str) -> dict:
    """Return basic image metadata (size, extension, dimensions if PIL available)."""
    p = Path(path)
    info: dict = {
        "path": str(p),
        "size_bytes": p.stat().st_size if p.exists() else 0,
        "extension": p.suffix.lower(),
    }
    try:
        from PIL import Image  # type: ignore

        with Image.open(p) as img:
            info["width"], info["height"] = img.size
            info["mode"] = img.mode
    except Exception:
        pass
    return info
