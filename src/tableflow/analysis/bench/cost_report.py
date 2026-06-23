"""Aggregate token / cost / duration numbers from per-flag usage.json files."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, Dict, List


def collect(results_root: str) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for path in sorted(Path(results_root).glob("flag-*/usage.json")):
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
    for r in rows:
        total_cost += float(r.get("cost_usd", 0.0) or 0.0)
        total_duration += int(r.get("duration_ms", 0) or 0)
        total_turns += int(r.get("num_turns", 0) or 0)
        total_tools += int(r.get("tool_call_count", 0) or 0)
        repaired += 1 if r.get("repaired") else 0
        parse_errors += 1 if r.get("parse_error") else 0
        usage = r.get("usage") or {}
        for k, v in usage.items():
            if isinstance(v, (int, float)):
                token_totals[k] = token_totals.get(k, 0) + int(v)
    return {
        "flags": len(rows),
        "total_cost_usd": round(total_cost, 6),
        "total_duration_ms": total_duration,
        "total_turns": total_turns,
        "total_tool_calls": total_tools,
        "repaired_flags": repaired,
        "parse_error_flags": parse_errors,
        "token_totals": token_totals,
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
