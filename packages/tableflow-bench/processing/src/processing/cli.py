from __future__ import annotations

import argparse
import json
import os
from datetime import datetime
from pathlib import Path

from .contracts import BACKENDS, CATEGORIES, DEFAULT_MODEL, workspace_runtime_policy
from .dataset import inspect_dataset, load_cases, select_cases
from .preflight import run_preflight
from .reporting import build_report
from .runner import run_backend
from .scoring import (
    OFFICIAL_VISUAL_BASE_URL,
    OFFICIAL_VISUAL_MODEL,
    score_backend,
)


def _project_root() -> Path:
    return Path(os.getenv("TABLEFLOW_BENCH_PROJECT_ROOT", str(Path.cwd()))).expanduser().resolve()


def default_data_root() -> Path:
    return Path(os.getenv("TABLEFLOW_BENCH_SB2_DATA_ROOT",
                          str(_project_root() / "packages" / "tableflow-bench" / "processing" / "data" / "third_party" / "spreadsheetbench2" / "data")))


def default_official_repo() -> Path:
    return default_data_root().parent


def default_output_root() -> Path:
    return _project_root() / "runs" / "spreadsheetbench2"


def main(argv: list[str] | None = None) -> int:
    _load_project_config()
    args = _parser().parse_args(argv)
    if args.command == "inspect":
        print(json.dumps(inspect_dataset(args.data_root), ensure_ascii=False, indent=2))
        return 0

    if args.command == "preflight":
        backends = BACKENDS if args.backend == "all" else (args.backend,)
        report = run_preflight(
            base_url=_base_url(args),
            api_key=_api_key(args),
            model=args.model,
            output_path=args.output,
            backends=backends,
            timeout_sec=args.timeout_sec,
        )
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report["ready"] else 2

    if args.command == "run":
        if args.cost_cap is not None and args.credit_rates is None:
            raise SystemExit('--cost-cap requires explicit --credit-rates; refusing a guessed tariff')
        if not args.all_tasks and not args.task and args.limit is None:
            raise SystemExit(
                "Refusing an implicit full run. Use --task, --limit, or --all-tasks explicitly."
            )
        all_cases = load_cases(args.data_root)
        cases = select_cases(
            all_cases,
            categories=args.category,
            task_uids=args.task,
            limit=None if args.all_tasks else args.limit,
        )
        backends = BACKENDS if args.backend == "all" else (args.backend,)
        run_id = args.run_id or datetime.now().strftime("%Y%m%d-%H%M%S")
        runtime_policy = workspace_runtime_policy(
            allow_paid=args.allow_paid, ledger=args.budget_ledger, cap=args.max_total_credits,
            rates=args.credit_rates, precise_queries=args.precise_queries,
            protocol=args.our_protocol) if 'our' in backends else {}
        run_root = args.output_root.expanduser().resolve() / run_id
        base_url = _base_url(args)
        api_key = _api_key(args)
        if not args.skip_preflight:
            preflight = run_preflight(
                base_url=base_url,
                api_key=api_key,
                model=args.model,
                output_path=run_root / "preflight.json",
                backends=backends,
                timeout_sec=min(args.timeout_sec, 180),
            )
            if not preflight["ready"]:
                print(json.dumps(preflight, ensure_ascii=False, indent=2))
                print(f"Preflight failed; no benchmark tasks were started. Report: {run_root / 'preflight.json'}")
                return 2
        summaries = [
            run_backend(
                cases,
                backend=backend,
                model=args.model,
                base_url=base_url,
                api_key=api_key,
                run_root=run_root,
                workers=args.workers,
                timeout_sec=args.timeout_sec,
                max_infra_attempts=args.max_infra_attempts,
                context_window=args.context_window,
                resume=not args.no_resume,
                cost_cap=args.cost_cap,
                cost_reserve=args.cost_reserve,
                runtime_env=runtime_policy if backend == 'our' else {},
                credit_rates=tuple(args.credit_rates) if args.credit_rates else None,
            )
            for backend in backends
        ]
        print(json.dumps(summaries, ensure_ascii=False, indent=2))
        print(f"Run directory: {run_root}")
        return 0

    if args.command == "score":
        backends = BACKENDS if args.backend == "all" else (args.backend,)
        reports = [
            score_backend(
                data_root=args.data_root,
                official_repo=args.official_repo,
                run_root=args.run_root,
                backend=backend,
                workers=args.workers,
                refresh_formula_cache=not args.no_refresh_formulas,
                task_uids=set(args.task) if args.task else None,
                visual_api_key=None if args.skip_visual else _vlm_api_key(),
                visual_base_url=args.visual_base_url,
                visual_model=args.visual_model,
                visual_sleep_sec=args.visual_sleep_sec,
            )
            for backend in backends
        ]
        print(json.dumps(reports, ensure_ascii=False, indent=2))
        return 0

    if args.command == "report":
        text = build_report(
            run_root=args.run_root,
            output_path=args.output,
            input_rate=args.input_rate,
            output_rate=args.output_rate,
            cache_read_rate=args.cache_read_rate,
            cache_write_rate=args.cache_write_rate,
        )
        print(f"Report written: {Path(args.output).resolve()} ({len(text)} chars)")
        return 0

    raise SystemExit(f"Unsupported command: {args.command}")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Independent SpreadsheetBench 2 evaluation for the Processing module"
    )
    commands = parser.add_subparsers(dest="command", required=True)

    inspect = commands.add_parser("inspect", help="Validate the dataset without running agents")
    inspect.add_argument("--data-root", type=Path, default=default_data_root())

    preflight = commands.add_parser(
        "preflight",
        help="Verify the model, provider protocols, and required CLI versions",
    )
    _provider_args(preflight)
    preflight.add_argument("--backend", choices=(*BACKENDS, "all"), default="all")
    preflight.add_argument("--timeout-sec", type=int, default=180)
    preflight.add_argument("--output", type=Path, required=True)

    run = commands.add_parser("run", help="Generate workbooks with one or all backends")
    run.add_argument("--data-root", type=Path, default=default_data_root())
    run.add_argument("--output-root", type=Path, default=default_output_root())
    run.add_argument("--run-id")
    run.add_argument("--backend", choices=(*BACKENDS, "all"), default="all")
    _provider_args(run)
    run.add_argument("--category", action="append", choices=CATEGORIES)
    run.add_argument("--task", action="append", help="Task id or Category/id; repeatable")
    run.add_argument("--limit", type=int)
    run.add_argument("--all-tasks", action="store_true")
    run.add_argument("--workers", type=int, default=1)
    run.add_argument("--timeout-sec", type=int, default=1800)
    run.add_argument("--max-infra-attempts", type=int, default=3)
    run.add_argument(
        "--context-window",
        type=int,
        default=int(os.getenv("TABLEFLOW_BENCH_CONTEXT_WINDOW", "200000")),
    )
    run.add_argument(
        "--skip-preflight",
        action="store_true",
        help="Skip separate paid provider probes; the first pending task is the health check",
    )
    run.add_argument("--no-resume", action="store_true")
    run.add_argument('--allow-paid', action='store_true', help='Explicitly authorize Our SDK paid generation')
    run.add_argument('--budget-ledger', type=Path, help='Our shared SQLite campaign ledger (not peer proxy budgets)')
    run.add_argument('--max-total-credits', type=float, help='Our cumulative campaign limit, including prior ledger entries')
    run.add_argument('--credit-rates', type=float, nargs=4, metavar=('INPUT', 'OUTPUT', 'CACHE_READ', 'CACHE_WRITE'),
                     help='Explicit credits per million tokens; used by Our SDK and persisted-token reporting')
    run.add_argument('--precise-queries', action='store_true', help='Expose optional precise workbook queries to Our (default off)')
    run.add_argument('--our-protocol', choices=('anthropic_messages', 'openai_chat', 'openai_responses'), default='anthropic_messages')
    run.add_argument(
        "--cost-cap",
        type=float,
        help="Stop after persisted token cost reaches cap minus reserve",
    )
    run.add_argument(
        "--cost-reserve",
        type=float,
        default=0.0,
        help="Keep this amount below --cost-cap for in-flight attempts",
    )

    score = commands.add_parser(
        "score",
        help="Run the official non-visual and Visualization evaluators",
    )
    score.add_argument("--data-root", type=Path, default=default_data_root())
    score.add_argument("--official-repo", type=Path, default=default_official_repo())
    score.add_argument("--run-root", type=Path, required=True)
    score.add_argument("--backend", choices=(*BACKENDS, "all"), default="all")
    score.add_argument("--workers", type=int, default=4)
    score.add_argument("--task", action="append", help="Category/id; repeatable")
    score.add_argument(
        "--no-refresh-formulas",
        action="store_true",
        help="Debug only: official value scores may be invalid",
    )
    score.add_argument(
        "--skip-visual",
        action="store_true",
        help="Skip the official Visualization VLM evaluator",
    )
    score.add_argument(
        "--visual-base-url",
        default=os.getenv("TABLEFLOW_BENCH_VLM_BASE_URL", OFFICIAL_VISUAL_BASE_URL),
    )
    score.add_argument(
        "--visual-model",
        default=os.getenv("TABLEFLOW_BENCH_VLM_MODEL", OFFICIAL_VISUAL_MODEL),
    )
    score.add_argument("--visual-sleep-sec", type=float, default=8.0)

    report = commands.add_parser("report", help="Build a factual Markdown report")
    report.add_argument("--run-root", type=Path, required=True)
    report.add_argument("--output", type=Path, required=True)
    report.add_argument("--input-rate", type=float)
    report.add_argument("--output-rate", type=float)
    report.add_argument("--cache-read-rate", type=float)
    report.add_argument("--cache-write-rate", type=float)
    return parser


def _provider_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument(
        "--base-url",
        default=(
            os.getenv("TABLEFLOW_BENCH_BASE_URL")
            or os.getenv("DF_LAB_API_URL")
            or os.getenv("DF_API_URL")
        ),
    )


def _load_project_config() -> None:
    # Importing the SDK invokes its existing root config.py/config.local.py loader.
    import tableflow  # noqa: F401


def _base_url(args: argparse.Namespace) -> str:
    value = getattr(args, "base_url", None)
    if not value:
        raise SystemExit("No base URL configured; set TABLEFLOW_BENCH_BASE_URL")
    return str(value).rstrip("/")


def _api_key(args: argparse.Namespace) -> str:
    value = (
        os.getenv("TABLEFLOW_BENCH_API_KEY")
        or os.getenv("DF_LAB_API_KEY")
        or os.getenv("DF_API_KEY")
    )
    if not value:
        raise SystemExit("No API key configured; set TABLEFLOW_BENCH_API_KEY")
    return str(value)


def _vlm_api_key() -> str | None:
    value = os.getenv("TABLEFLOW_BENCH_VLM_API_KEY") or os.getenv("VLM_API_KEY")
    return str(value) if value else None


if __name__ == "__main__":
    raise SystemExit(main())
