"""Aggregate HDR-Bench extraction SDK cost reports."""

from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List


def load_rows(run_dir: str) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for path in sorted(Path(run_dir).glob("*_results.json")):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if isinstance(payload, list):
            rows.extend(x for x in payload if isinstance(x, dict))
    return rows


def aggregate(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    details = Counter(str(r.get("match_detail")) for r in rows)
    return {
        "tasks": len(rows),
        "success": sum(1 for r in rows if r.get("success")),
        "exact_match": sum(1 for r in rows if r.get("result_match")),
        "input_tokens": sum(int(r.get("llm_input_tokens") or 0) for r in rows),
        "output_tokens": sum(int(r.get("llm_output_tokens") or 0) for r in rows),
        "total_tokens": sum(int(r.get("llm_total_tokens") or 0) for r in rows),
        "cost": round(sum(float(r.get("cost") or 0.0) for r in rows), 8),
        "attempts": sum(int(r.get("attempts") or 0) for r in rows),
        "duration_seconds": round(sum(float(r.get("execution_time") or 0.0) for r in rows), 3),
        "match_details": dict(details),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Aggregate extraction SDK cost")
    parser.add_argument("--run-dir", required=True)
    parser.add_argument("--out", default=None)
    args = parser.parse_args()
    rows = load_rows(args.run_dir)
    payload = {"summary": aggregate(rows), "rows": rows}
    if args.out:
        Path(args.out).write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, default=str),
            encoding="utf-8",
        )
    print(json.dumps(payload["summary"], ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
