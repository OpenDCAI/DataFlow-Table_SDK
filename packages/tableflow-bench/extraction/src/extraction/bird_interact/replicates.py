"""Audit-preserving aggregation for repeated BIRD benchmark runs."""

from __future__ import annotations

from collections import Counter, defaultdict
from statistics import mean, median
from typing import Any, Iterable

from .metrics import _percentile
from .models import BirdRunRecord, RunPricing


_INFRA_ERRORS = {"infra_failure", "cleanup_failure"}


def _model_name(record: BirdRunRecord) -> str:
    metadata = record.metadata or {}
    return str(metadata.get("resolved_model") or metadata.get("model") or "unknown")


def _run_id(record: BirdRunRecord) -> str:
    metadata = record.metadata or {}
    value = str(metadata.get("run_id") or "").strip()
    if not value:
        raise ValueError("Each repeated-run record must contain metadata.run_id.")
    return value


def _canonical_replicate_records(
    records: Iterable[BirdRunRecord],
) -> tuple[list[BirdRunRecord], int]:
    """Keep one final record per task within each declared replicate.

    A retried transient API/service failure remains in raw JSONL but cannot
    consume a replicate slot. Agent failures remain a valid measured outcome.
    """

    groups: dict[tuple[str, str, str, str], list[BirdRunRecord]] = defaultdict(list)
    raw_count = 0
    for record in records:
        raw_count += 1
        groups[(record.backend, record.mode, _model_name(record), _run_id(record), record.task_id)].append(record)

    canonical: list[BirdRunRecord] = []
    for attempts in groups.values():
        completed = [row for row in attempts if row.error_class not in _INFRA_ERRORS]
        canonical.append(completed[-1] if completed else attempts[-1])
    return canonical, raw_count - len(canonical)


def _score_stats(values: list[float]) -> dict[str, float]:
    if not values:
        return {"mean": 0.0, "min": 0.0, "max": 0.0, "range": 0.0}
    minimum, maximum = min(values), max(values)
    return {
        "mean": mean(values),
        "min": minimum,
        "max": maximum,
        "range": maximum - minimum,
    }


def _summarize_one_run(
    rows: list[BirdRunRecord], pricing: RunPricing | None
) -> dict[str, Any]:
    elapsed = [row.elapsed_seconds for row in rows]
    error_counts = Counter(row.error_class or "none" for row in rows)
    total_cost = (
        sum(
            pricing.estimate_cost(
                input_tokens=row.input_tokens,
                output_tokens=row.output_tokens,
                cached_input_tokens=row.cached_input_tokens,
            )
            for row in rows
        )
        if pricing
        else None
    )
    return {
        "task_count": len(rows),
        "phase1_success_rate": sum(row.phase1_passed for row in rows) / len(rows),
        "phase2_success_rate": sum(row.phase2_passed for row in rows) / len(rows),
        "average_reward": sum(row.total_reward for row in rows) / len(rows),
        "latency_seconds": {
            "mean": mean(elapsed),
            "p50": median(elapsed),
            "p90": _percentile(elapsed, 0.9),
        },
        "average_interactions": mean(row.interaction_count for row in rows),
        "average_bird_coins": (
            mean(float(row.bird_coins_used or 0.0) for row in rows)
            if any(row.bird_coins_used is not None for row in rows)
            else None
        ),
        "tokens": {
            "input": sum(row.input_tokens for row in rows),
            "output": sum(row.output_tokens for row in rows),
            "cached_input": sum(row.cached_input_tokens for row in rows),
        },
        "api_cost_usd": total_cost,
        "errors": dict(sorted(error_counts.items())),
    }


def summarize_replicates(
    records: Iterable[BirdRunRecord],
    *,
    expected_replicates: int = 3,
    expected_task_count: int = 300,
    pricing: RunPricing | None = None,
) -> dict[str, Any]:
    """Summarize repeated runs without collapsing independent replicates."""

    if expected_replicates < 1 or expected_task_count < 1:
        raise ValueError("Expected replicate and task counts must be positive.")
    canonical, duplicate_attempt_count = _canonical_replicate_records(records)
    by_run: dict[tuple[str, str, str, str], list[BirdRunRecord]] = defaultdict(list)
    for record in canonical:
        by_run[(record.backend, record.mode, _model_name(record), _run_id(record))].append(record)

    grouped: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
    for (backend, mode, model, run_id), rows in sorted(by_run.items()):
        run_summary = _summarize_one_run(rows, pricing)
        run_summary.update(
            {
                "backend": backend,
                "mode": mode,
                "model": model,
                "run_id": run_id,
                "complete": (
                    len(rows) == expected_task_count
                    and not any(row.error_class in _INFRA_ERRORS for row in rows)
                ),
            }
        )
        grouped[(backend, mode, model)].append(run_summary)

    summary: dict[str, Any] = {
        "_run_audit": {
            "expected_replicates": expected_replicates,
            "expected_task_count": expected_task_count,
            "raw_attempt_count": len(canonical) + duplicate_attempt_count,
            "canonical_attempt_count": len(canonical),
            "duplicate_attempt_count": duplicate_attempt_count,
        }
    }
    for (backend, mode, model), runs in sorted(grouped.items()):
        complete_runs = [row for row in runs if row["complete"]]
        metrics = {
            "phase1_success_rate": _score_stats([row["phase1_success_rate"] for row in complete_runs]),
            "phase2_success_rate": _score_stats([row["phase2_success_rate"] for row in complete_runs]),
            "average_reward": _score_stats([row["average_reward"] for row in complete_runs]),
            "mean_latency_seconds": _score_stats([row["latency_seconds"]["mean"] for row in complete_runs]),
            "p50_latency_seconds": _score_stats([row["latency_seconds"]["p50"] for row in complete_runs]),
            "p90_latency_seconds": _score_stats([row["latency_seconds"]["p90"] for row in complete_runs]),
            "average_interactions": _score_stats([row["average_interactions"] for row in complete_runs]),
        }
        if pricing:
            metrics["api_cost_usd"] = _score_stats(
                [float(row["api_cost_usd"] or 0.0) for row in complete_runs]
            )
        summary[f"{backend}:{mode}:{model}"] = {
            "backend": backend,
            "mode": mode,
            "model": model,
            "run_count": len(runs),
            "complete_run_count": len(complete_runs),
            "expected_replicates": expected_replicates,
            "runs": runs,
            "metrics": metrics,
        }
    return summary


def render_replicate_markdown(summary: dict[str, Any]) -> str:
    """Render the required mean and min/max score spread for the report."""

    lines = [
        "# BIRD-Interact Repeated-Run Summary",
        "",
        "| Backend | Model | Complete runs | P1 mean [min, max] | P2 mean [min, max] | Reward mean [min, max] | Mean latency s [min, max] |",
        "| --- | --- | ---: | --- | --- | --- | --- |",
    ]
    for key, row in sorted(summary.items()):
        if key.startswith("_"):
            continue
        metrics = row["metrics"]
        def formatted(name: str) -> str:
            value = metrics[name]
            return f"{value['mean']:.4f} [{value['min']:.4f}, {value['max']:.4f}]"
        lines.append(
            "| {backend} | {model} | {complete}/{total} | {p1} | {p2} | {reward} | {latency} |".format(
                backend=row["backend"],
                model=row["model"],
                complete=row["complete_run_count"],
                total=row["expected_replicates"],
                p1=formatted("phase1_success_rate"),
                p2=formatted("phase2_success_rate"),
                reward=formatted("average_reward"),
                latency=formatted("mean_latency_seconds"),
            )
        )
    audit = summary.get("_run_audit") or {}
    lines.extend(
        [
            "",
            "Raw JSONL remains authoritative. Transient infrastructure attempts are retained but do not consume a replicate slot.",
            f"Audit: {audit.get('duplicate_attempt_count', 0)} duplicate/retried raw attempt(s) were canonicalized within declared runs.",
            "",
        ]
    )
    return "\n".join(lines)
