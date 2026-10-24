"""Metrics: token usage → cost at Sonnet list prices, and timing rollups."""

from __future__ import annotations

from .config import (
    PRICE_CACHE_READ_PER_MTOK,
    PRICE_CACHE_WRITE_PER_MTOK,
    PRICE_INPUT_PER_MTOK,
    PRICE_OUTPUT_PER_MTOK,
)


def normalize_usage(usage: dict) -> dict:
    """Fold OpenAI-style and Claude-style usage into one canonical dict.

    Canonical keys: input_tokens, output_tokens, cache_read_tokens,
    cache_write_tokens (all int, >= 0).
    """
    raw = usage or {}
    cache_read = int(
        raw.get("cache_read_tokens")
        or raw.get("cache_read_input_tokens")
        or (raw.get("prompt_tokens_details") or {}).get("cached_tokens")
        or 0
    )
    cache_write = int(
        raw.get("cache_write_tokens")
        or raw.get("cache_creation_input_tokens")
        or (raw.get("prompt_tokens_details") or {}).get("cache_write_tokens")
        or 0
    )
    input_total = int(raw.get("input_tokens") or raw.get("prompt_tokens") or 0)
    output = int(raw.get("output_tokens") or raw.get("completion_tokens") or 0)
    # For OpenAI-style payloads input_total already contains cache_read.
    input_uncached = max(0, input_total - cache_read)
    return {
        "input_tokens": input_uncached,
        "cache_read_tokens": cache_read,
        "cache_write_tokens": cache_write,
        "output_tokens": output,
    }


def merge_usage(usages: list[dict]) -> dict:
    total = {"input_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0, "output_tokens": 0}
    for usage in usages:
        for key, value in normalize_usage(usage).items():
            total[key] += value
    return total


def usage_cost_usd(usage: dict) -> float:
    u = normalize_usage(usage)
    return (
        u["input_tokens"] * PRICE_INPUT_PER_MTOK
        + u["output_tokens"] * PRICE_OUTPUT_PER_MTOK
        + u["cache_read_tokens"] * PRICE_CACHE_READ_PER_MTOK
        + u["cache_write_tokens"] * PRICE_CACHE_WRITE_PER_MTOK
    ) / 1_000_000


def summarize_results(results: list) -> dict:
    """Roll up HarnessResult objects into a report block."""
    n = len(results)
    if n == 0:
        return {"tasks": 0}
    ok = sum(1 for r in results if r.ok)
    productive = sorted(r.productive_time_sec for r in results)
    wall = sorted(r.wall_time_sec for r in results)
    cost = sum(r.total_cost_usd for r in results)
    usage = merge_usage([r.usage for r in results])

    def pct(seq, p):
        idx = min(len(seq) - 1, int(round(p / 100 * (len(seq) - 1))))
        return round(seq[idx], 2)

    return {
        "tasks": n,
        "produced_prediction": ok,
        "accuracy_known": None,  # filled by evaluator
        "time_sec": {
            "productive_mean": round(sum(productive) / n, 2),
            "productive_p50": pct(productive, 50),
            "productive_p90": pct(productive, 90),
            "wall_mean": round(sum(wall) / n, 2),
        },
        "cost_usd": {
            "total": round(cost, 4),
            "mean_per_task": round(cost / n, 4),
        },
        "tokens": usage,
        "infra_retries_total": sum(r.infra_retries for r in results),
    }
