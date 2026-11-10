from __future__ import annotations

import argparse
import json
import os
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from typing import Any

from .contracts import BACKENDS, SDK_VARIANTS
from .sheetcopilot_dataset import (
    SHEETCOPILOT_MODELS,
    SHEETCOPILOT_SCOPES,
    inspect_sheetcopilot_dataset,
    load_sheetcopilot_cases,
    select_sheetcopilot_cases,
)
from .sheetcopilot_runner import (
    plan_sheetcopilot_condition,
    run_sheetcopilot_condition,
    sheetcopilot_backend_cli_version,
)
from .sheetcopilot_scoring import (
    GT_VERSIONS,
    build_sheetcopilot_comparison,
    score_sheetcopilot_condition,
)


def _project_root() -> Path:
    return Path(os.getenv("TABLEFLOW_BENCH_PROJECT_ROOT", str(Path.cwd()))).expanduser().resolve()


def default_data_root() -> Path:
    return Path(os.getenv("TABLEFLOW_BENCH_SHEETCOPILOT_ROOT",
                          str(_project_root() / "packages" / "tableflow-bench" / "processing" / "data" / "third_party" / "sheetcopilot")))


def default_output_root() -> Path:
    return _project_root() / "runs" / "sheetcopilot"


def main(argv: list[str] | None = None) -> int:
    _load_project_config()
    args = _parser().parse_args(argv)
    if args.command == "inspect":
        report = inspect_sheetcopilot_dataset(args.data_root)
        report["cli_versions"] = {
            "claude_code": sheetcopilot_backend_cli_version("claude_code"),
            "codex": sheetcopilot_backend_cli_version("codex"),
        }
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0

    backends = _selected_backends(args)
    models = _selected_models(args)

    if args.command in {"plan", "run"}:
        if not args.all_tasks and not args.task and args.limit is None:
            raise SystemExit(
                "Refusing an implicit full run. Use --task, --limit, or --all-tasks."
            )
        cases = select_sheetcopilot_cases(
            load_sheetcopilot_cases(args.data_root),
            scope=args.scope,
            task_uids=args.task,
            limit=None if args.all_tasks else args.limit,
        )
        run_id = args.run_id or datetime.now().strftime("%Y%m%d-%H%M%S")
        run_root = args.output_root.expanduser().resolve() / run_id
        plans = [
            plan_sheetcopilot_condition(
                cases,
                backend=backend,
                model=model,
                run_root=run_root,
                repeats=args.repeats,
                through_repeat=args.through_repeat,
                sdk_variant=args.sdk_variant,
                sdk_source_root=args.sdk_source_root,
            )
            for backend in backends
            for model in models
        ]
        if args.command == "plan" or not args.execute:
            print(
                json.dumps(
                    {
                        "run_root": str(run_root),
                        "scope": args.scope,
                        "conditions": plans,
                        "execute": False,
                        "paid_calls_started": False,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            if args.command == "run":
                print("Dry run only. Add --execute to start paid benchmark tasks.")
            return 0

        base_url = _base_url(args)
        api_key = _api_key()
        if args.condition_workers < 1:
            raise SystemExit("--condition-workers must be positive")

        def run_one(condition: tuple[str, str]) -> dict[str, Any]:
            backend, model = condition
            return run_sheetcopilot_condition(
                cases,
                backend=backend,
                model=model,
                base_url=base_url,
                api_key=api_key,
                run_root=run_root,
                scope=args.scope,
                repeats=args.repeats,
                workers=args.workers,
                timeout_sec=args.timeout_sec,
                model_call_limit=args.model_call_limit,
                max_api_failures_per_repeat=args.max_api_failures,
                context_window=args.context_window,
                resume=not args.no_resume,
                max_new_valid_repeats=args.max_new_valid_repeats,
                through_repeat=args.through_repeat,
                sdk_variant=args.sdk_variant,
                sdk_source_root=args.sdk_source_root,
            )

        conditions = [(backend, model) for backend in backends for model in models]
        summaries: list[dict[str, Any]] = []
        if args.condition_workers == 1:
            summaries = [run_one(condition) for condition in conditions]
        else:
            with ThreadPoolExecutor(max_workers=args.condition_workers) as pool:
                futures = {pool.submit(run_one, condition): condition for condition in conditions}
                for future in as_completed(futures):
                    summaries.append(future.result())
        print(json.dumps(summaries, ensure_ascii=False, indent=2))
        print(f"Run directory: {run_root}")
        return 0 if all(item.get("halt") is None for item in summaries) else 2

    if args.command == "score":
        reports = []
        for backend in backends:
            for model in models:
                reports.append(
                    score_sheetcopilot_condition(
                        data_root=args.data_root,
                        official_repo=args.official_repo,
                        run_root=args.run_root,
                        backend=backend,
                        model=model,
                        gt_version=args.gt_version,
                        force_rescore=args.force_rescore,
                        input_rate_per_million=args.input_rate,
                        output_rate_per_million=args.output_rate,
                        cache_read_rate_per_million=args.cache_read_rate,
                        cache_write_rate_per_million=args.cache_write_rate,
                        through_repeat=args.through_repeat,
                        allow_partial=args.allow_partial,
                    )
                )
        print(json.dumps(reports, ensure_ascii=False, indent=2))
        return 0

    if args.command == "compare":
        comparison = build_sheetcopilot_comparison(
            run_root=args.run_root,
            backends=backends,
            models=models,
            gt_version=args.gt_version,
        )
        print(json.dumps(comparison, ensure_ascii=False, indent=2))
        return 0

    raise SystemExit(f"Unsupported command: {args.command}")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Module-level SheetCopilot evaluation for TableFlow Processing"
    )
    commands = parser.add_subparsers(dest="command", required=True)

    inspect = commands.add_parser("inspect", help="Validate public data and CLI versions")
    inspect.add_argument("--data-root", type=Path, default=default_data_root())

    plan = commands.add_parser("plan", help="Show exact pending work without API calls")
    _selection_args(plan)
    _condition_args(plan)
    plan.add_argument("--output-root", type=Path, default=default_output_root())
    plan.add_argument("--run-id", required=True)
    _pilot_args(plan)

    run = commands.add_parser(
        "run",
        help="Run generation; dry-run unless --execute is supplied",
    )
    _selection_args(run)
    _condition_args(run)
    run.add_argument("--output-root", type=Path, default=default_output_root())
    run.add_argument("--run-id")
    run.add_argument("--execute", action="store_true")
    run.add_argument("--base-url")
    run.add_argument("--workers", type=int, default=2)
    run.add_argument("--condition-workers", type=int, default=1)
    run.add_argument("--timeout-sec", type=int, default=1800)
    run.add_argument("--model-call-limit", type=int, default=50)
    run.add_argument("--max-api-failures", type=int, default=2)
    run.add_argument(
        "--context-window",
        type=int,
        default=int(os.getenv("TABLEFLOW_BENCH_CONTEXT_WINDOW", "200000")),
    )
    run.add_argument(
        "--max-new-valid-repeats",
        type=int,
        help="Paid pilot guard applied independently to each backend/model condition",
    )
    run.add_argument("--no-resume", action="store_true")
    _pilot_args(run)

    score = commands.add_parser("score", help="Score complete runs with official comparator")
    score.add_argument("--data-root", type=Path, default=default_data_root())
    score.add_argument("--official-repo", type=Path, default=default_data_root())
    score.add_argument("--run-root", type=Path, required=True)
    _condition_args(score)
    score.add_argument("--gt-version", choices=tuple(GT_VERSIONS), default="v1")
    score.add_argument("--force-rescore", action="store_true")
    score.add_argument(
        "--allow-partial",
        action="store_true",
        help="Score only currently terminal tasks; final scoring remains strict",
    )
    score.add_argument("--input-rate", type=float)
    score.add_argument("--output-rate", type=float)
    score.add_argument("--cache-read-rate", type=float)
    score.add_argument("--cache-write-rate", type=float)
    score.add_argument(
        "--through-repeat",
        type=int,
        choices=(1, 2, 3),
        help="Write an interim official score through this repeat",
    )

    compare = commands.add_parser("compare", help="Combine condition reports into one matrix")
    compare.add_argument("--run-root", type=Path, required=True)
    _condition_args(compare)
    compare.add_argument("--gt-version", choices=tuple(GT_VERSIONS), default="v1")
    return parser


def _selection_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--data-root", type=Path, default=default_data_root())
    parser.add_argument("--scope", choices=SHEETCOPILOT_SCOPES, default="processing")
    parser.add_argument("--task", action="append", help="Order_SheetName; repeatable")
    parser.add_argument("--limit", type=int)
    parser.add_argument("--all-tasks", action="store_true")


def _condition_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--backend", action="append", choices=BACKENDS)
    parser.add_argument("--all-backends", action="store_true")
    parser.add_argument("--model", action="append", help="Provider model identifier; repeatable")
    parser.add_argument("--all-models", action="store_true")


def _pilot_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--repeats",
        type=int,
        choices=(1, 2, 3),
        default=3,
        help="Number of independent runs planned for every selected task",
    )
    parser.add_argument(
        "--through-repeat",
        type=int,
        choices=(1, 2, 3),
        help="Schedule every selected task only through this repeat",
    )
    parser.add_argument(
        "--sdk-variant",
        choices=SDK_VARIANTS,
        default="original",
        help="Source provenance label; snapshot requires an explicitly selected frozen SDK source",
    )
    parser.add_argument(
        "--sdk-source-root",
        type=Path,
        help=(
            "Frozen source root containing tableflow/processing; requires "
            "--backend our --sdk-variant snapshot"
        ),
    )


def _selected_backends(args: argparse.Namespace) -> tuple[str, ...]:
    if args.all_backends and args.backend:
        raise SystemExit("Use either --backend or --all-backends")
    if args.all_backends:
        return BACKENDS
    if not args.backend:
        raise SystemExit("Select --backend (repeatable) or --all-backends")
    return tuple(dict.fromkeys(args.backend))


def _selected_models(args: argparse.Namespace) -> tuple[str, ...]:
    if args.all_models and args.model:
        raise SystemExit("Use either --model or --all-models")
    if args.all_models:
        return SHEETCOPILOT_MODELS
    if not args.model:
        raise SystemExit("Select --model (repeatable) or --all-models")
    return tuple(dict.fromkeys(args.model))


def _load_project_config() -> None:
    import tableflow  # noqa: F401


def _base_url(args: argparse.Namespace) -> str:
    value = (
        args.base_url
        or os.getenv("TABLEFLOW_BENCH_BASE_URL")
        or os.getenv("DF_LAB_API_URL")
        or os.getenv("DF_API_URL")
    )
    if not value:
        raise SystemExit("No base URL configured; set TABLEFLOW_BENCH_BASE_URL")
    return str(value).rstrip("/")


def _api_key() -> str:
    value = (
        os.getenv("TABLEFLOW_BENCH_API_KEY")
        or os.getenv("DF_LAB_API_KEY")
        or os.getenv("DF_API_KEY")
    )
    if not value:
        raise SystemExit("No API key configured; set TABLEFLOW_BENCH_API_KEY")
    return str(value)


if __name__ == "__main__":
    raise SystemExit(main())
