"""Adapter that hands SDK-produced detailed_results.json to the existing
benchmark scoring script (Benchmark打包/eval_with_stratification.py).

The scoring side is intentionally untouched so that GPT-4o still grades the
Claude-generated insights, matching the README's evaluation contract.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)


def _flag_name(p: Path) -> str:
    return p.parent.name if p.name == "result.json" else p.name


def collect_results(results_root: str) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    root = Path(results_root)
    if not root.exists():
        return rows
    for result_path in sorted(root.glob("flag-*/result.json")):
        try:
            with open(result_path, "r", encoding="utf-8") as fh:
                payload = json.load(fh)
        except Exception as exc:
            logger.warning("skip %s: %s", result_path, exc)
            continue
        flag = _flag_name(result_path.parent if result_path.name == "result.json" else result_path)
        rows.append(
            {
                "flag": flag,
                "summary": payload.get("summary", ""),
                "synthesized_insights": payload.get("synthesized_insights", []),
                "raw_insights": payload.get("raw_insights", []),
                "detailed_appendix": payload.get("detailed_appendix", {}),
                "meta": payload.get("meta", {}),
                "_meta": payload.get("_meta", {}),
            }
        )
    return rows


def write_detailed_results(rows: List[Dict[str, Any]], output_path: str) -> str:
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    with open(out, "w", encoding="utf-8") as fh:
        json.dump(rows, fh, ensure_ascii=False, indent=2, default=str)
    return str(out)


def run_score_script(script_path: str, detailed_path: str, extra_args: Optional[List[str]] = None) -> int:
    if not Path(script_path).exists():
        raise FileNotFoundError(script_path)
    cmd = ["python", script_path, "--results", detailed_path]
    if extra_args:
        cmd.extend(extra_args)
    logger.info("invoking scorer: %s", " ".join(cmd))
    return subprocess.call(cmd)


def main() -> None:  # pragma: no cover
    parser = argparse.ArgumentParser(description="Score insight_sdk_cc results")
    parser.add_argument("--results-root", required=True)
    parser.add_argument(
        "--score-script",
        default="../Benchmark打包/eval_with_stratification.py",
    )
    parser.add_argument("--out", default="./detailed_results.json")
    parser.add_argument("--extra", nargs="*", default=[])
    args = parser.parse_args()

    rows = collect_results(args.results_root)
    detailed_path = write_detailed_results(rows, args.out)
    code = run_score_script(args.score_script, detailed_path, args.extra)
    if code != 0:
        raise SystemExit(code)


if __name__ == "__main__":  # pragma: no cover
    main()
