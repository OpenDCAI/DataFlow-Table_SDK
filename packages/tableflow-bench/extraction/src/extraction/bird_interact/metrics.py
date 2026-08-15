"""Metric aggregation and transparent API-cost accounting for BIRD runs."""

from __future__ import annotations

import json
import math
from collections import Counter, defaultdict
from pathlib import Path
from statistics import median
from typing import Any, Iterable

from .models import BirdRunRecord, RunPricing


def load_records(paths: Iterable[str | Path]) -> list[BirdRunRecord]:
    records: list[BirdRunRecord] = []
    for raw_path in paths:
        path = Path(raw_path)
        with path.open(encoding="utf-8") as handle:
            for line in handle:
                if line.strip():
                    records.append(BirdRunRecord(**json.loads(line)))
    return records


def _canonical_task_records(records: Iterable[BirdRunRecord]) -> tuple[list[BirdRunRecord], int]:
    """Choose one reportable attempt per task without deleting raw evidence.

    A resumable process can be interrupted after one record has been flushed
    while an outer supervisor reports a later infrastructure failure. Reports
    must not count both attempts as separate benchmark tasks. Within one run,
    prefer the latest complete record; if every attempt failed, preserve the
    final failure. A final report should still aggregate one declared run at a
    time; raw JSONL remains the source of audit history.
    """
    grouped: dict[tuple[str, str, str], list[BirdRunRecord]] = defaultdict(list)
    raw_count = 0
    for record in records:
        raw_count += 1
        grouped[(record.backend, record.mode, record.task_id)].append(record)
    canonical: list[BirdRunRecord] = []
    for attempts in grouped.values():
        complete = [row for row in attempts if row.error_class is None]
        canonical.append(complete[-1] if complete else attempts[-1])
    return canonical, raw_count - len(canonical)


def _percentile(values: list[float], percentile: float) -> float:
    if not values:
        return 0.0
    ranked = sorted(values)
    position = (len(ranked) - 1) * percentile
    lower, upper = math.floor(position), math.ceil(position)
    if lower == upper:
        return ranked[lower]
    return ranked[lower] + (ranked[upper] - ranked[lower]) * (position - lower)


def summarize(records: Iterable[BirdRunRecord], pricing: RunPricing | None = None) -> dict[str, Any]:
    grouped: dict[tuple[str, str], list[BirdRunRecord]] = defaultdict(list)
    raw_records = list(records)
    raw_counts = Counter((record.backend, record.mode) for record in raw_records)
    canonical, duplicate_attempt_count = _canonical_task_records(raw_records)
    for record in canonical:
        grouped[(record.backend, record.mode)].append(record)

    summary: dict[str, Any] = {}
    for (backend, mode), rows in sorted(grouped.items()):
        elapsed = [row.elapsed_seconds for row in rows]
        total_cost = sum(
            pricing.estimate_cost(
                input_tokens=row.input_tokens,
                output_tokens=row.output_tokens,
                cached_input_tokens=row.cached_input_tokens,
            )
            for row in rows
        ) if pricing else None
        error_counts = Counter(row.error_class or "none" for row in rows)
        summary[f"{backend}:{mode}"] = {
            "backend": backend,
            "mode": mode,
            "task_count": len(rows),
            "phase1_success_rate": sum(row.phase1_passed for row in rows) / len(rows),
            "phase2_success_rate": sum(row.phase2_passed for row in rows) / len(rows),
            "average_reward": sum(row.total_reward for row in rows) / len(rows),
            "latency_seconds": {
                "mean": sum(elapsed) / len(elapsed),
                "p50": median(elapsed),
                "p90": _percentile(elapsed, 0.9),
            },
            "average_interactions": sum(row.interaction_count for row in rows) / len(rows),
            "average_bird_coins": (
                sum(row.bird_coins_used or 0.0 for row in rows) / len(rows)
                if any(row.bird_coins_used is not None for row in rows)
                else None
            ),
            "tokens": {
                "input": sum(row.input_tokens for row in rows),
                "output": sum(row.output_tokens for row in rows),
                "cached_input": sum(row.cached_input_tokens for row in rows),
            },
            "api_cost_usd": total_cost,
            "average_api_cost_usd": total_cost / len(rows) if total_cost is not None else None,
            "errors": dict(sorted(error_counts.items())),
            "raw_attempt_count": raw_counts[(backend, mode)],
            "duplicate_attempt_count": raw_counts[(backend, mode)] - len(rows),
        }
    # Duplicate attempts are rare and should not affect quality metrics. Keep
    # the count visible at report level so an interrupted batch is auditable.
    if duplicate_attempt_count:
        summary["_run_audit"] = {
            "raw_attempt_count": len(canonical) + duplicate_attempt_count,
            "canonical_task_count": len(canonical),
            "duplicate_attempt_count": duplicate_attempt_count,
        }
    return summary


def write_summary(summary: dict[str, Any], output_path: str | Path) -> None:
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
