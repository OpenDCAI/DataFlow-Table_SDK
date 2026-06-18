from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterable


def summarize_records(records: Iterable[dict[str, Any]]) -> dict[str, Any]:
    rows = list(records)
    completed = [row for row in rows if row.get("status") in {"completed", "skipped_existing"}]
    successes = [row for row in completed if bool(row.get("success"))]
    total_cost = sum(_float(row.get("usage", {}).get("total_cost_usd")) for row in completed)
    total_elapsed = sum(_float(row.get("elapsed_sec")) for row in rows)
    total_input = sum(_int(row.get("usage", {}).get("usage", {}).get("input_tokens")) for row in completed)
    total_cache = sum(
        _int(row.get("usage", {}).get("usage", {}).get("cache_read_input_tokens"))
        for row in completed
    )
    total_output = sum(_int(row.get("usage", {}).get("usage", {}).get("output_tokens")) for row in completed)
    return {
        "task_count": len(rows),
        "completed_count": len(completed),
        "success_count": len(successes),
        "accuracy": len(successes) / len(completed) if completed else 0.0,
        "status_counts": _counts(row.get("status", "") for row in rows),
        "total_cost_usd": total_cost,
        "avg_cost_usd": total_cost / len(completed) if completed else 0.0,
        "total_elapsed_sec": total_elapsed,
        "avg_elapsed_sec": total_elapsed / len(rows) if rows else 0.0,
        "input_tokens": total_input,
        "cache_read_input_tokens": total_cache,
        "output_tokens": total_output,
        "cache_hit_rate": total_cache / total_input if total_input else 0.0,
    }


def load_jsonl(path: str | Path) -> list[dict[str, Any]]:
    rows = []
    with Path(path).open("r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    return rows


def write_summary(records_path: str | Path, output_path: str | Path) -> dict[str, Any]:
    summary = summarize_records(load_jsonl(records_path))
    Path(output_path).write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    return summary


def _counts(values: Iterable[str]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for value in values:
        key = str(value or "unknown")
        counts[key] = counts.get(key, 0) + 1
    return counts


def _float(value: Any) -> float:
    try:
        return float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0
