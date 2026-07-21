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
  TABLEFLOW_VISION_MODEL                                — vision model (default: same as DF_MODEL / get_model())
  TABLEFLOW_VISION_TIMEOUT                              — per-call timeout seconds (default 60)
"""

from __future__ import annotations

import base64
import logging
import mimetypes
import os
from pathlib import Path
from typing import Optional, Tuple

from .config import get_model

logger = logging.getLogger(__name__)

VISION_MODEL = os.environ.get("TABLEFLOW_VISION_MODEL") or get_model()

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
    """Extract a tabular image into a GitHub-flavored markdown table.

    The prompt is tuned for real-world forms and tables: merged/spanning cells,
    nested headers, and empty cells in blank forms. The model is told to keep
    the original grid geometry so the output round-trips into a spreadsheet.
    """
    img = _encode_image(path)
    if img is None:
        return ""
    prompt = (
        "你是表格识别专家。把这张图片里的表格/表单**完整、精确**地转成 "
        "GitHub 风格的 Markdown 表格。严格遵守：\n"
        "1. 逐格还原：保持与图片完全一致的行数、列数和单元格位置。"
        "不要遗漏任何一行或一列，不要自行合并或拆分。\n"
        "2. 合并单元格：一个跨多列的单元格，在它覆盖的每一列都放同样的内容；"
        "跨多行的同理，每行都重复其内容。这样网格才能对齐。\n"
        "3. 嵌套表头：若某个表头下面又分了子列（如「有关人员」下分"
        "「姓名/学历/专业…」），把子列全部展开成独立的列。\n"
        "4. 空单元格：保留为空（写成空白），不要跳过、不要用占位符填充。"
        "空白表单也要把字段名和所有空格子如实输出。\n"
        "5. 单位与符号：原样保留（如 m²、台、（元））。\n"
        "6. 只输出 Markdown 表格本身，不要任何解释文字、不要代码围栏。\n"
        "如果图片中确实没有任何表格结构，返回空字符串。"
    )
    out = _chat(prompt, img, model)
    return out or ""


def extract_image_table_structured(
    path: str, model: str = VISION_MODEL
) -> Optional[dict]:
    """Extract a table/form image into the neutral grid representation.

    Returns a dict ({title, n_rows, n_cols, cells:[{row,col,text,rowspan,
    colspan}]}) or None. This preserves merged cells and nested headers, unlike
    the flat Markdown path — so the result round-trips into Excel with real
    merged cells. Falls back to parsing a Markdown table if the model returns
    Markdown instead of JSON.
    """
    from .table_repr import parse_model_json, table_from_markdown

    img = _encode_image(path)
    if img is None:
        return None
    prompt = (
        "你是表格识别专家。把图片里的表格/表单结构**精确**地转成 JSON。\n"
        "输出严格符合此 schema（只输出 JSON，不要解释、不要代码围栏）：\n"
        "{\n"
        '  "title": "表格标题或表单名（没有就空字符串）",\n'
        '  "n_rows": 行数, "n_cols": 列数,\n'
        '  "cells": [\n'
        '    {"row":0,"col":0,"text":"单元格文字","rowspan":1,"colspan":1}\n'
        "  ]\n"
        "}\n"
        "规则：\n"
        "1. row/col 从 0 开始，是单元格左上角在网格中的位置。\n"
        "2. 合并单元格：只输出它左上角那一个 cell，用 rowspan/colspan 标明"
        "它跨几行几列。不要为被覆盖的格子重复输出。\n"
        "3. 空单元格可以省略不写（不在 cells 里列出即可）；但 n_rows/n_cols "
        "必须反映完整网格，空白表单也要给出正确的行列数。\n"
        "4. 嵌套表头按它实际占据的行列位置和跨度如实表达。\n"
        "5. 单位/符号原样保留（m²、台、（元）等）。\n"
        "6. 逐格核对，行列数和跨度要和图片完全一致。\n"
        "如果图片中没有任何表格结构，输出 {\"cells\":[]}。"
    )
    out = _chat(prompt, img, model)
    if not out:
        return None
    table = parse_model_json(out)
    if table is None:
        # model may have ignored the schema and returned Markdown
        table = table_from_markdown(out)
    return table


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
