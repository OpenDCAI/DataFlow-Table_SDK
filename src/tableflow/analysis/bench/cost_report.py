"""Aggregate token / cost / duration numbers from per-flag usage.json files."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, Dict, List


def collect(results_root: str) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for path in sorted(Path(results_root).glob("*/usage.json")):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                payload = json.load(fh)
        except Exception:
            continue
        rows.append({"flag": path.parent.name, **payload})
    return rows


def aggregate(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    total_cost = 0.0
    total_duration = 0
    total_turns = 0
    total_tools = 0
    token_totals: Dict[str, int] = {}
    repaired = 0
    parse_errors = 0
    routes: Dict[str, List[Dict[str, Any]]] = {}
    phase_totals: Dict[str, int] = {}
    phase_counts: Dict[str, int] = {}
    tool_durations: Dict[str, List[int]] = {}
    for r in rows:
        total_cost += float(r.get("cost_usd", 0.0) or 0.0)
        total_duration += int(r.get("duration_ms", 0) or 0)
        total_turns += int(r.get("num_turns", 0) or 0)
        total_tools += int(r.get("tool_call_count", 0) or 0)
        repaired += 1 if r.get("repaired") else 0
        parse_errors += 1 if r.get("parse_error") else 0
        route_name = str((r.get("route") or {}).get("mode") or "legacy")
        routes.setdefault(route_name, []).append(r)
        for phase, value in (r.get("phase_timings") or {}).items():
            if isinstance(value, (int, float)):
                phase_totals[phase] = phase_totals.get(phase, 0) + int(value)
                phase_counts[phase] = phase_counts.get(phase, 0) + 1
        for metric in r.get("tool_metrics") or []:
            if not isinstance(metric, dict):
                continue
            name = str(metric.get("name") or "unknown")
            duration = int(metric.get("duration_ms") or 0)
            tool_durations.setdefault(name, []).append(duration)
        usage = r.get("usage") or {}
        for k, v in usage.items():
            if isinstance(v, (int, float)):
                token_totals[k] = token_totals.get(k, 0) + int(v)
    def percentile(values: List[int], ratio: float) -> int:
        if not values:
            return 0
        ordered = sorted(values)
        index = min(len(ordered) - 1, max(0, int(round((len(ordered) - 1) * ratio))))
        return ordered[index]

    def route_summary(items: List[Dict[str, Any]]) -> Dict[str, Any]:
        durations = [int(item.get("duration_ms") or 0) for item in items]
        ttfts = [int(item.get("ttft_ms") or 0) for item in items if item.get("ttft_ms") is not None]
        return {
            "runs": len(items),
            "duration_p50_ms": percentile(durations, 0.5),
            "duration_p90_ms": percentile(durations, 0.9),
            "duration_max_ms": max(durations, default=0),
            "ttft_p50_ms": percentile(ttfts, 0.5),
            "avg_tool_calls": round(
                sum(int(item.get("tool_call_count") or 0) for item in items) / len(items),
                2,
            ),
            "parse_error_runs": sum(1 for item in items if item.get("parse_error")),
        }

    return {
        "flags": len(rows),
        "total_cost_usd": round(total_cost, 6),
        "total_duration_ms": total_duration,
        "total_turns": total_turns,
        "total_tool_calls": total_tools,
        "repaired_flags": repaired,
        "parse_error_flags": parse_errors,
        "token_totals": token_totals,
        "route_breakdown": {
            name: route_summary(items) for name, items in sorted(routes.items())
        },
        "phase_average_ms": {
            phase: round(total / phase_counts[phase], 2)
            for phase, total in sorted(phase_totals.items())
        },
        "tool_latency": {
            name: {
                "calls": len(values),
                "p50_ms": percentile(values, 0.5),
                "p90_ms": percentile(values, 0.9),
                "max_ms": max(values, default=0),
            }
            for name, values in sorted(tool_durations.items())
        },
    }


def main() -> None:  # pragma: no cover
    parser = argparse.ArgumentParser(description="Aggregate cost/usage")
    parser.add_argument("--results-root", required=True)
    parser.add_argument("--out", default=None)
    args = parser.parse_args()
    rows = collect(args.results_root)
    summary = aggregate(rows)
    payload = {"per_flag": rows, "summary": summary}
    if args.out:
        Path(args.out).write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":  # pragma: no cover
    main()
