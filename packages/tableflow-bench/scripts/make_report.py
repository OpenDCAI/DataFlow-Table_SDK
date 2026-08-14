"""Aggregate benchmark JSONL files into a Markdown comparison report."""

from __future__ import annotations

import argparse
import json
from pathlib import Path


def load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def pct(value: object) -> str:
    return "-" if value is None else f"{float(value) * 100:.2f}%"


def money(value: object) -> str:
    return "$-" if value is None else f"${float(value):.4f}"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--runs", required=True)
    parser.add_argument("--output", required=True)
    args = parser.parse_args()
    root = Path(args.runs)
    summaries = sorted(root.rglob("summary.json"))
    lines = [
        "# DataFlow-Table module benchmark report",
        "",
        "Primary matrix: Our SDK, Claude Code, and Codex, all using `claude-sonnet-5` in headless mode.",
        "",
        "## Metric definitions",
        "",
        "- **DABench accuracy**: exact match after numeric formatting normalization; a task is correct only when every referenced numeric value matches within `1e-6`.",
        "- **T2RBench**: NAC (numeric answer correctness), ICC (intermediate calculation/code correctness), GEC (gold explanation/content correctness), and their macro average over available labels.",
        "- **VisEval**: validity (non-empty chart artifacts), legality (supported chart type and columns exist), and readability (valid PNG dimensions plus non-empty title). The aggregate is their arithmetic mean; these checks are deterministic and do not inspect pixels semantically.",
        "- **Efficiency**: wall-clock task latency in milliseconds; report mean, p50, and p95 where available. Failed tasks remain in the denominator for throughput accounting.",
        "- **API cost**: `input_tokens * input_rate + output_tokens * output_rate + cache_read_tokens * cache_read_rate + cache_write_tokens * cache_write_rate`, divided by 1,000,000. Rates come from `TABLE_PRICE_JSON` or the documented Sonnet defaults in `analysis/common.py`; explicit gateway cost fields take precedence.",
        "",
        "## Results",
        "",
        "| Benchmark | Agent | Tasks | Accuracy / VisEval | NAC | ICC | GEC | Mean latency | p95 latency | Cost |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for summary_path in summaries:
        summary = load(summary_path)
        benchmark = summary.get("benchmark", summary_path.parent.parent.name)
        lines.append("| {benchmark} | {agent} | {tasks} | {accuracy} | {nac} | {icc} | {gec} | {latency} ms | {p95} ms | {cost} |".format(
            benchmark=benchmark,
            agent=summary.get("agent", "-"),
            tasks=summary.get("tasks", summary.get("sample_size", "-")),
            accuracy=pct(summary.get("accuracy", summary.get("vis_eval_score"))),
            nac=pct(summary.get("nac")),
            icc=pct(summary.get("icc")),
            gec=pct(summary.get("gec")),
            latency=f"{float(summary['latency_ms_mean']):.0f}" if summary.get("latency_ms_mean") is not None else "-",
            p95=f"{float(summary['latency_ms_p95']):.0f}" if summary.get("latency_ms_p95") is not None else "-",
            cost=money(summary.get("cost_usd")),
        ))
    lines.extend(["", "## Reproducibility", "", "Each JSONL row stores task id, model, prompt hash, latency, token counts, cost, and failure type. Dataset revisions and the fixed sampling seed are recorded in each summary.", ""])
    Path(args.output).write_text("\n".join(lines), encoding="utf-8")


if __name__ == "__main__":
    main()
