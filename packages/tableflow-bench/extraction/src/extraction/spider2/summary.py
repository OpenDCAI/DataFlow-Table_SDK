"""Audit-preserving summaries for repeated Spider 2.0-Lite runs."""

from __future__ import annotations

import json
import math
from collections import Counter, defaultdict
from pathlib import Path
from statistics import mean, median
from typing import Any, Iterable

from .runner import SpiderRunRecord


def _percentile(values: list[float], percentile: float) -> float:
    if not values:
        return 0.0
    ranked = sorted(values)
    position = (len(ranked) - 1) * percentile
    lower, upper = math.floor(position), math.ceil(position)
    if lower == upper:
        return ranked[lower]
    return ranked[lower] + (ranked[upper] - ranked[lower]) * (position - lower)


def _stats(values: list[float]) -> dict[str, float]:
    if not values:
        return {"mean": 0.0, "min": 0.0, "max": 0.0, "range": 0.0}
    minimum, maximum = min(values), max(values)
    return {"mean": mean(values), "min": minimum, "max": maximum, "range": maximum - minimum}


def load_records(paths: Iterable[str | Path]) -> list[SpiderRunRecord]:
    records: list[SpiderRunRecord] = []
    for raw_path in paths:
        with Path(raw_path).open(encoding="utf-8") as handle:
            for line in handle:
                if line.strip():
                    records.append(SpiderRunRecord(**json.loads(line)))
    return records


def load_official_scores(paths: Iterable[str | Path]) -> dict[tuple[str, str, str], dict[str, Any]]:
    scores: dict[tuple[str, str, str], dict[str, Any]] = {}
    for raw_path in paths:
        row = json.loads(Path(raw_path).read_text(encoding="utf-8"))
        key = (str(row["backend"]), str(row["model"]), str(row["run_id"]))
        scores[key] = row
    return scores


def summarize_replicates(
    records: Iterable[SpiderRunRecord],
    *,
    official_scores: dict[tuple[str, str, str], dict[str, Any]] | None = None,
    expected_replicates: int = 3,
    expected_task_count: int = 547,
    input_price: float | None = None,
    output_price: float | None = None,
    cached_input_price: float = 0.0,
) -> dict[str, Any]:
    """Keep all raw attempts but aggregate only complete declared repeats."""

    by_task: dict[tuple[str, str, str, str], list[SpiderRunRecord]] = defaultdict(list)
    raw_count = 0
    for record in records:
        raw_count += 1
        by_task[(record.backend, record.model, record.run_id, record.task_id)].append(record)
    canonical: list[SpiderRunRecord] = []
    for attempts in by_task.values():
        succeeded = [row for row in attempts if row.error_class is None]
        canonical.append(succeeded[-1] if succeeded else attempts[-1])

    by_run: dict[tuple[str, str, str], list[SpiderRunRecord]] = defaultdict(list)
    for record in canonical:
        by_run[(record.backend, record.model, record.run_id)].append(record)
    grouped: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for key, rows in sorted(by_run.items()):
        backend, model, run_id = key
        elapsed = [row.elapsed_seconds for row in rows]
        tokens = {
            "input": sum(row.input_tokens for row in rows),
            "output": sum(row.output_tokens for row in rows),
            "cached_input": sum(row.cached_input_tokens for row in rows),
        }
        cost = None
        if input_price is not None and output_price is not None:
            cost = (
                tokens["input"] * input_price
                + tokens["output"] * output_price
                + tokens["cached_input"] * cached_input_price
            ) / 1_000_000
        score = (official_scores or {}).get(key)
        grouped[(backend, model)].append(
            {
                "backend": backend,
                "model": model,
                "run_id": run_id,
                "task_count": len(rows),
                "complete": len(rows) == expected_task_count and not any(row.error_class for row in rows),
                "generation_success_rate": sum(row.error_class is None for row in rows) / len(rows),
                "latency_seconds": {"mean": mean(elapsed), "p50": median(elapsed), "p90": _percentile(elapsed, 0.9)},
                "tokens": tokens,
                "api_cost_usd": cost,
                "errors": dict(sorted(Counter(row.error_class or "none" for row in rows).items())),
                "official_score": score,
            }
        )

    summary: dict[str, Any] = {
        "_run_audit": {
            "expected_replicates": expected_replicates,
            "expected_task_count": expected_task_count,
            "raw_attempt_count": raw_count,
            "canonical_attempt_count": len(canonical),
            "retried_attempt_count": raw_count - len(canonical),
        }
    }
    for (backend, model), runs in sorted(grouped.items()):
        complete = [run for run in runs if run["complete"] and run["official_score"]]
        summary[f"{backend}:{model}"] = {
            "backend": backend,
            "model": model,
            "run_count": len(runs),
            "complete_scored_run_count": len(complete),
            "expected_replicates": expected_replicates,
            "runs": runs,
            "metrics": {
                "full_547_score": _stats([float(run["official_score"]["score_on_full_547"]) for run in complete]),
                "mean_latency_seconds": _stats([float(run["latency_seconds"]["mean"]) for run in complete]),
                "p50_latency_seconds": _stats([float(run["latency_seconds"]["p50"]) for run in complete]),
                "p90_latency_seconds": _stats([float(run["latency_seconds"]["p90"]) for run in complete]),
                "api_cost_usd": _stats([float(run["api_cost_usd"] or 0.0) for run in complete]),
            },
        }
    return summary


def write_summary(summary: dict[str, Any], output_path: str | Path) -> None:
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
