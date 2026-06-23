"""OpenAI-compatible vision client.

Falls back to a stub description when no API credentials are configured so the
SDK pipeline still works in offline / unit-test scenarios.
"""

from __future__ import annotations

import base64
import logging
import mimetypes
import os
from pathlib import Path
from typing import Optional

from ..config import VISION_API_BASE_ENV, VISION_API_KEY_ENV, VISION_MODEL

logger = logging.getLogger(__name__)


def _encode_image(path: str) -> Optional[str]:
    p = Path(path)
    if not p.exists():
        return None
    mime, _ = mimetypes.guess_type(str(p))
    if not mime:
        mime = "image/png"
    data = base64.b64encode(p.read_bytes()).decode("ascii")
    return f"data:{mime};base64,{data}"


def _client():
    try:
        from openai import OpenAI  # type: ignore
    except Exception:  # pragma: no cover
        return None
    api_key = os.environ.get(VISION_API_KEY_ENV) or os.environ.get("OPENAI_API_KEY")
    if not api_key:
        return None
    base_url = os.environ.get(VISION_API_BASE_ENV) or os.environ.get("OPENAI_BASE_URL")
    kwargs = {"api_key": api_key}
    if base_url:
        kwargs["base_url"] = base_url
    try:
        return OpenAI(**kwargs)
    except Exception as exc:  # pragma: no cover
        logger.warning("OpenAI client init failed: %s", exc)
        return None


def _chat(prompt: str, image_data_url: str, model: str) -> Optional[str]:
    client = _client()
    if client is None:
        return None
    try:
        resp = client.chat.completions.create(
            model=model,
            messages=[
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {"type": "image_url", "image_url": {"url": image_data_url}},
                    ],
                }
            ],
            temperature=0.0,
        )
        return (resp.choices[0].message.content or "").strip()
    except Exception as exc:  # pragma: no cover
        logger.warning("Vision call failed: %s", exc)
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
