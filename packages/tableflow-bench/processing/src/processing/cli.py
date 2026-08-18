from __future__ import annotations

import argparse
import json
import os
from collections import Counter
from contextlib import nullcontext
from pathlib import Path
from typing import Any

from .core_audit import audit_processing_core
from .dataset import CATEGORIES, SpreadsheetBenchTask, load_spreadsheetbench2
from .preflight import run_preflight
from .report import build_report
from .runner import run_benchmark
from .scoring import score_official_non_visual
from .stream_bridge import StreamBridge


DEFAULT_MODEL = "openai/gpt-oss-120b"


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if args.command == "inspect":
        tasks = load_spreadsheetbench2(args.dataset_root)
        print(json.dumps({"total": len(tasks), "categories": Counter(task.category for task in tasks)}, indent=2))
        return 0
    if args.command == "preflight":
        report = run_preflight(
            base_url=args.base_url,
            api_key=_api_key(args),
            model=args.model,
            output_path=args.output,
            timeout_sec=args.timeout_sec,
        )
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report["model_list_ok"] else 2
    if args.command == "run":
        tasks = _select_tasks(load_spreadsheetbench2(args.dataset_root), args)
        backends = ("our", "claude_code", "codex") if args.backend == "all" else (args.backend,)
        summaries = []
        bridge_context = StreamBridge(args.base_url) if args.stream_bridge else nullcontext(None)
        with bridge_context as bridge:
            effective_base_url = bridge.base_url if bridge is not None else args.base_url
            for backend in backends:
                summaries.append(
                    run_benchmark(
                        tasks,
                        backend=backend,
                        model=args.model,
                        base_url=effective_base_url,
                        api_key=_api_key(args),
                        output_root=args.output_root,
                        workers=args.workers,
                        timeout_sec=args.timeout_sec,
                        max_infra_attempts=args.max_infra_attempts,
                        resume=not args.no_resume,
                        transport_metadata={
                            "stream_bridge": args.stream_bridge,
                            "upstream_base_url": args.base_url,
                            "semantic_mutation": False,
                        },
                    )
                )
        print(json.dumps(summaries, ensure_ascii=False, indent=2))
        return 0
    if args.command == "score":
        backends = ("our", "claude_code", "codex") if args.backend == "all" else (args.backend,)
        reports = [
            score_official_non_visual(
                dataset_root=args.dataset_root,
                official_repo=args.official_repo,
                run_root=args.run_root,
                backend=backend,
                workers=args.workers,
                recalculate=args.recalculate,
                task_uids=set(args.task) if args.task else None,
            )
            for backend in backends
        ]
        print(json.dumps(reports, ensure_ascii=False, indent=2))
        return 0
    if args.command == "audit-core":
        report = audit_processing_core(args.source_root, args.output)
        print(json.dumps({"counts": report["counts"], "output": str(Path(args.output).resolve())}, indent=2))
        return 0
    if args.command == "report":
        build_report(
            run_root=args.run_root,
            output_path=args.output,
            model=args.model,
            input_rate=args.input_rate,
            output_rate=args.output_rate,
            cache_read_rate=args.cache_read_rate,
            cache_write_rate=args.cache_write_rate,
        )
        print(str(Path(args.output).resolve()))
        return 0
    parser.error(f"Unsupported command: {args.command}")
    return 2


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="SpreadsheetBench 2 Processing-module evaluation")
    subparsers = parser.add_subparsers(dest="command", required=True)

    inspect = subparsers.add_parser("inspect", help="Validate the dataset and print category counts")
    inspect.add_argument("--dataset-root", required=True)

    preflight = subparsers.add_parser("preflight", help="Check provider protocols and CLI versions")
    _provider_arguments(preflight)
    preflight.add_argument("--timeout-sec", type=int, default=180)
    preflight.add_argument("--output", required=True)

    run = subparsers.add_parser("run", help="Generate workbooks with one or all backends")
    run.add_argument("--dataset-root", required=True)
    run.add_argument("--output-root", required=True)
    run.add_argument("--backend", choices=("our", "claude_code", "codex", "all"), default="all")
    _provider_arguments(run)
    run.add_argument("--category", action="append", choices=CATEGORIES)
    run.add_argument("--task", action="append", help="Source id or Category/source-id; repeatable")
    run.add_argument("--limit", type=int)
    run.add_argument("--workers", type=int, default=10)
    run.add_argument("--timeout-sec", type=int, default=1800)
    run.add_argument("--max-infra-attempts", type=int, default=10)
    run.add_argument(
        "--stream-bridge",
        action="store_true",
        help="Convert non-stream upstream Responses/Messages into standard SSE without changing payload semantics",
    )
    run.add_argument("--no-resume", action="store_true")

    score = subparsers.add_parser("score", help="Run the pinned official non-visual evaluator")
    score.add_argument("--dataset-root", required=True)
    score.add_argument("--official-repo", required=True)
    score.add_argument("--run-root", required=True)
    score.add_argument("--backend", choices=("our", "claude_code", "codex", "all"), default="all")
    score.add_argument("--workers", type=int, default=4)
    score.add_argument("--recalculate", action="store_true")
    score.add_argument("--task", action="append", help="Category/source-id; repeatable for sampled scoring")

    audit = subparsers.add_parser("audit-core", help="Scan Processing runtime for benchmark-coupled behavior")
    audit.add_argument("--source-root", required=True)
    audit.add_argument("--output", required=True)

    report = subparsers.add_parser("report", help="Build the Markdown result report")
    report.add_argument("--run-root", required=True)
    report.add_argument("--output", required=True)
    report.add_argument("--model", default=DEFAULT_MODEL)
    report.add_argument("--input-rate", type=float)
    report.add_argument("--output-rate", type=float)
    report.add_argument("--cache-read-rate", type=float)
    report.add_argument("--cache-write-rate", type=float)
    return parser


def _provider_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument(
        "--base-url",
        default=os.getenv("TABLEFLOW_BENCH_BASE_URL")
        or os.getenv("DF_LAB_API_URL")
        or "http://127.0.0.1:13000",
    )
    parser.add_argument("--api-key", help="Prefer TABLEFLOW_BENCH_API_KEY or DF_LAB_API_KEY")


def _api_key(args: argparse.Namespace) -> str:
    key = (
        getattr(args, "api_key", None)
        or os.getenv("TABLEFLOW_BENCH_API_KEY")
        or os.getenv("DF_LAB_API_KEY")
        or os.getenv("DF_API_KEY")
    )
    if not key:
        raise SystemExit("No API key configured; set TABLEFLOW_BENCH_API_KEY or DF_LAB_API_KEY")
    return key


def _select_tasks(tasks: list[SpreadsheetBenchTask], args: argparse.Namespace) -> list[SpreadsheetBenchTask]:
    selected = tasks
    if args.category:
        categories = set(args.category)
        selected = [task for task in selected if task.category in categories]
    if args.task:
        names = set(args.task)
        selected = [task for task in selected if task.uid in names or task.source_id in names]
    if args.limit is not None:
        if args.limit < 1:
            raise SystemExit("--limit must be positive")
        selected = selected[: args.limit]
    if not selected:
        raise SystemExit("Task selection is empty")
    return selected


if __name__ == "__main__":
    raise SystemExit(main())
