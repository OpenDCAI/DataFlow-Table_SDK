"""Append-only provider usage ledger for long-running evaluations.

The task runner can be terminated after an upstream request has already been
billed. Recording each response at the local transport boundary preserves
usage even when the enclosing agent never returns a final result.
"""

from __future__ import annotations

import json
import os
import re
import time
import uuid
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


_REQUEST_ID = re.compile(r"request\s+id\s*:\s*([A-Za-z0-9_-]+)", re.IGNORECASE)


def _number(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except ValueError:
        return default


def _usage(payload: Mapping[str, Any] | None) -> dict[str, int]:
    data = payload.get("usage") if isinstance(payload, Mapping) else None
    if not isinstance(data, Mapping):
        data = {}
    details = data.get("prompt_tokens_details") or data.get("input_tokens_details") or {}
    if not isinstance(details, Mapping):
        details = {}
    return {
        "input_tokens": int(data.get("prompt_tokens") or data.get("input_tokens") or 0),
        "output_tokens": int(data.get("completion_tokens") or data.get("output_tokens") or 0),
        "cached_input_tokens": int(
            details.get("cached_tokens")
            or data.get("cached_input_tokens")
            or data.get("cache_read_input_tokens")
            or 0
        ),
    }


def append_usage_event(
    *,
    model: str,
    status: int | str,
    payload: Mapping[str, Any] | None = None,
    headers: Mapping[str, Any] | None = None,
    elapsed_ms: float | None = None,
    error: str | None = None,
    component: str | None = None,
) -> None:
    """Persist one upstream attempt without retaining prompts or completions."""

    destination = os.getenv("TABLEFLOW_USAGE_LEDGER", "").strip()
    if not destination:
        return
    usage = _usage(payload)
    input_price = _number("TABLEFLOW_INPUT_PRICE_PER_M", 3.0)
    output_price = _number("TABLEFLOW_OUTPUT_PRICE_PER_M", 9.0)
    cached_price = _number("TABLEFLOW_CACHED_INPUT_PRICE_PER_M", input_price)
    multiplier = _number("TABLEFLOW_PRICE_MULTIPLIER", 0.65)
    cached = min(usage["input_tokens"], usage["cached_input_tokens"])
    uncached = usage["input_tokens"] - cached
    estimated_cost = multiplier * (
        uncached * input_price + cached * cached_price + usage["output_tokens"] * output_price
    ) / 1_000_000

    request_id = ""
    if isinstance(payload, Mapping):
        request_id = str(payload.get("id") or "")
        provider_error = payload.get("error")
        if isinstance(provider_error, Mapping):
            error = error or str(provider_error.get("message") or provider_error.get("type") or "")
    if not request_id and headers:
        lowered = {str(key).lower(): value for key, value in headers.items()}
        request_id = str(lowered.get("x-request-id") or lowered.get("request-id") or "")
    if not request_id and error:
        match = _REQUEST_ID.search(error)
        if match:
            request_id = match.group(1)

    event = {
        "event_id": str(uuid.uuid4()),
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "monotonic_ns": time.monotonic_ns(),
        "component": component or os.getenv("TABLEFLOW_USAGE_COMPONENT", "unknown"),
        "model": model,
        "status": status,
        "request_id": request_id,
        **usage,
        "estimated_cost_usd": round(estimated_cost, 9),
        "pricing": {
            "input_per_m": input_price,
            "output_per_m": output_price,
            "cached_input_per_m": cached_price,
            "multiplier": multiplier,
        },
        "elapsed_ms": round(float(elapsed_ms), 3) if elapsed_ms is not None else None,
        "error": str(error or "")[:500],
    }
    path = Path(destination)
    path.parent.mkdir(parents=True, exist_ok=True)
    encoded = (json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    descriptor = os.open(path, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600)
    try:
        os.write(descriptor, encoded)
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
