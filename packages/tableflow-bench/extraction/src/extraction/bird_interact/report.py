"""Markdown report rendering for the BIRD-INTERACT evaluation document."""

from __future__ import annotations

from pathlib import Path
from typing import Any


def render_markdown(summary: dict[str, Any], *, pricing_formula: str) -> str:
    lines = [
        "# TableFlow Extraction: BIRD-INTERACT Evaluation",
        "",
        "## Protocol",
        "",
        "- Benchmark: BIRD-INTERACT, official evaluator and user simulator.",
        "- Modes: c-Interact and a-Interact. Each result row is one isolated task run.",
        "- Primary metric: official average reward; phase-1 and phase-2 success rates are reported separately.",
        "- Efficiency: end-to-end latency (mean/P50/P90), interaction count, and a-Interact bird-coin consumption.",
        f"- API cost formula: `{pricing_formula}`.",
        "",
        "## Results",
        "",
        "| Backend / mode | Tasks | P1 | P2 | Avg reward | Mean / P50 / P90 (s) | Avg interactions | Avg bird-coins | API cost (USD) |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for name, row in summary.items():
        if name.startswith("_"):
            continue
        latency = row["latency_seconds"]
        coins = row["average_bird_coins"]
        cost = row["api_cost_usd"]
        lines.append(
            "| {name} | {tasks} | {p1:.1%} | {p2:.1%} | {reward:.3f} | "
            "{mean:.2f} / {p50:.2f} / {p90:.2f} | {turns:.2f} | {coins} | {cost} |".format(
                name=name,
                tasks=row["task_count"],
                p1=row["phase1_success_rate"],
                p2=row["phase2_success_rate"],
                reward=row["average_reward"],
                mean=latency["mean"],
                p50=latency["p50"],
                p90=latency["p90"],
                turns=row["average_interactions"],
                coins="-" if coins is None else f"{coins:.2f}",
                cost="-" if cost is None else f"${cost:.4f}",
            )
        )
    lines.extend(["", "## Failure Accounting", ""])
    for name, row in summary.items():
        if name.startswith("_"):
            continue
        failures = ", ".join(f"{kind}: {count}" for kind, count in row["errors"].items())
        lines.append(f"- **{name}**: {failures or 'none'}")
    audit = summary.get("_run_audit")
    if isinstance(audit, dict):
        lines.extend(
            [
                "",
                "## Resume Audit",
                "",
                "- Raw attempt records: {raw}; canonical task records: {canonical}; "
                "duplicate/interrupted attempts excluded from metrics: {duplicates}.".format(
                    raw=audit.get("raw_attempt_count", 0),
                    canonical=audit.get("canonical_task_count", 0),
                    duplicates=audit.get("duplicate_attempt_count", 0),
                ),
            ]
        )
    return "\n".join(lines) + "\n"


def write_markdown(content: str, output_path: str | Path) -> None:
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
