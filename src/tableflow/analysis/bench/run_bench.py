"""Batch runner for DataCrossBench under the SDK orchestrator."""

from __future__ import annotations

import argparse
import json
import logging
import os
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..config import DEFAULT_BASE_SAVEDIR, DEFAULT_MODEL
from ..insight_entry import InsightEntry

logger = logging.getLogger(__name__)


def _flag_dirs(bench_root: Path) -> List[Path]:
    if not bench_root.exists():
        return []
    return sorted(p for p in bench_root.iterdir() if p.is_dir() and p.name.startswith("flag-"))


def _flag_index(name: str) -> Optional[int]:
    if not name.startswith("flag-"):
        return None
    try:
        return int(name.split("-", 1)[1])
    except Exception:
        return None


def _entry_kwargs(args: argparse.Namespace) -> Dict[str, Any]:
    return {
        "model_name": args.model,
        "base_savedir": args.results_root,
        "max_turns": args.max_turns,
        "subagent_max_turns": args.subagent_max_turns,
        "output_mode": args.output_mode,
    }


def _run_one(folder: str, kwargs: Dict[str, Any]) -> Dict[str, Any]:
    entry = InsightEntry(**kwargs)
    started = time.time()
    try:
        payload = entry.analyze_folder(folder)
        return {
            "folder": folder,
            "status": "success",
            "duration_seconds": round(time.time() - started, 3),
            "summary": payload.get("summary", ""),
            "synthesized_insights": payload.get("synthesized_insights", []),
            "raw_insights": payload.get("raw_insights", []),
            "_meta": payload.get("_meta", {}),
        }
    except Exception as exc:
        logger.exception("flag failed: %s", folder)
        return {
            "folder": folder,
            "status": "error",
            "duration_seconds": round(time.time() - started, 3),
            "error": str(exc),
        }


def run_batch(
    bench_root: str,
    flag_nums: Optional[List[int]],
    kwargs: Dict[str, Any],
    max_workers: int = 1,
) -> Dict[str, Any]:
    root = Path(bench_root)
    folders = _flag_dirs(root)
    if flag_nums is not None:
        wanted = set(flag_nums)
        folders = [f for f in folders if _flag_index(f.name) in wanted]
    results: List[Dict[str, Any]] = []
    if max_workers <= 1:
        for f in folders:
            results.append(_run_one(str(f), kwargs))
    else:
        with ProcessPoolExecutor(max_workers=max_workers) as pool:
            futures = {pool.submit(_run_one, str(f), kwargs): f for f in folders}
            for fut in as_completed(futures):
                results.append(fut.result())
    summary_path = Path(kwargs["base_savedir"]) / "batch_summary.json"
    summary_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "bench_root": str(root),
        "total": len(results),
        "succeeded": sum(1 for r in results if r["status"] == "success"),
        "failed": sum(1 for r in results if r["status"] != "success"),
        "results": results,
    }
    with open(summary_path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2, default=str)
    return payload


def main() -> None:  # pragma: no cover - CLI
    parser = argparse.ArgumentParser(description="Run dataflow_analysis on DataCrossBench")
    parser.add_argument("--bench-root", default="./DataCrossBench")
    parser.add_argument("--results-root", default=DEFAULT_BASE_SAVEDIR)
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--output-mode", default="detailed")
    parser.add_argument("--max-turns", type=int, default=40)
    parser.add_argument("--subagent-max-turns", type=int, default=12)
    parser.add_argument("--max-workers", type=int, default=1)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--first", type=int)
    group.add_argument("--range", nargs=2, type=int, metavar=("START", "END"))
    group.add_argument("--flags", nargs="+", type=int)
    group.add_argument("--all", action="store_true")
    args = parser.parse_args()

    flag_nums: Optional[List[int]] = None
    if args.first is not None:
        flag_nums = list(range(1, args.first + 1))
    elif args.range:
        flag_nums = list(range(args.range[0], args.range[1] + 1))
    elif args.flags:
        flag_nums = list(args.flags)

    payload = run_batch(args.bench_root, flag_nums, _entry_kwargs(args), args.max_workers)
    print(json.dumps({k: v for k, v in payload.items() if k != "results"}, indent=2))


if __name__ == "__main__":  # pragma: no cover
    main()
