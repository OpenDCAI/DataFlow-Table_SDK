"""Re-run flags whose previous result was missing, errored, or unparsable."""

from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path
from typing import Any, Dict, List

from ..config import DEFAULT_BASE_SAVEDIR, DEFAULT_MODEL
from ..insight_entry import InsightEntry

logger = logging.getLogger(__name__)


def _is_failed(usage_path: Path) -> bool:
    if not usage_path.exists():
        return True
    try:
        with open(usage_path, "r", encoding="utf-8") as fh:
            payload = json.load(fh)
    except Exception:
        return True
    return bool(payload.get("parse_error"))


def collect_failed(bench_root: str, results_root: str) -> List[Path]:
    bench = Path(bench_root)
    out: List[Path] = []
    for flag_dir in sorted(bench.glob("flag-*")):
        usage_path = Path(results_root) / flag_dir.name / "usage.json"
        if _is_failed(usage_path):
            out.append(flag_dir)
    return out


def main() -> None:  # pragma: no cover
    parser = argparse.ArgumentParser(description="Re-run failed flags")
    parser.add_argument("--bench-root", required=True)
    parser.add_argument("--results-root", default=DEFAULT_BASE_SAVEDIR)
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--output-mode", default="detailed")
    parser.add_argument("--max-turns", type=int, default=40)
    args = parser.parse_args()

    failed = collect_failed(args.bench_root, args.results_root)
    if not failed:
        print("No failed flags found.")
        return
    entry = InsightEntry(
        model_name=args.model,
        base_savedir=args.results_root,
        output_mode=args.output_mode,
        max_turns=args.max_turns,
    )
    rerun: List[Dict[str, Any]] = []
    for folder in failed:
        try:
            payload = entry.analyze_folder(str(folder))
            rerun.append({"folder": str(folder), "status": "success",
                          "summary": payload.get("summary", "")})
        except Exception as exc:
            logger.exception("rerun failed: %s", folder)
            rerun.append({"folder": str(folder), "status": "error", "error": str(exc)})
    out_path = Path(args.results_root) / "rerun_summary.json"
    out_path.write_text(
        json.dumps({"reran": rerun}, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"Re-ran {len(rerun)} flags. Summary at {out_path}")


if __name__ == "__main__":  # pragma: no cover
    main()
