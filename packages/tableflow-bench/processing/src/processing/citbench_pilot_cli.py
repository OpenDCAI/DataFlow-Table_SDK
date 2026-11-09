from __future__ import annotations

import argparse
import json
import os
from datetime import datetime
from pathlib import Path

from .citbench_dataset import load_citbench_offline_cases, select_citbench_cases
from .citbench_pilot import build_citbench_pilot, score_citbench_pilot_condition
from .citbench_pilot_runner import (
    condition_root,
    plan_citbench_pilot_condition,
    run_citbench_pilot_condition,
)
from .contracts import BACKENDS, SDK_VARIANTS
from .cli import _project_root
from .citbench_cli import default_data_root as default_source_root
from .sheetcopilot_dataset import SHEETCOPILOT_MODELS


def default_dataset_root() -> Path:
    return Path(os.getenv("TABLEFLOW_BENCH_CITBENCH_DATA_ROOT",
                          str(_project_root() / "runs" / "citbench" / "dataset")))


def default_output_root() -> Path:
    return _project_root() / "runs" / "citbench" / "experiments"


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "build":
        report = build_citbench_pilot(args.source_root, args.dataset_root)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0

    if args.command in {"plan", "run"}:
        cases = select_citbench_cases(
            load_citbench_offline_cases(args.dataset_root),
            task_uids=args.task,
            limit=args.limit,
        )
        if not args.all_tasks and not args.task and args.limit is None:
            raise SystemExit("Use --task, --limit, or --all-tasks")
        run_id = args.run_id or datetime.now().strftime("%Y%m%d-%H%M%S")
        run_root = args.output_root.expanduser().resolve() / run_id
        conditions = [
            (backend, model)
            for backend in _selected(args.backend, args.all_backends, BACKENDS, "backend")
            for model in _selected(args.model, args.all_models, SHEETCOPILOT_MODELS, "model")
        ]
        if args.command == "plan" or not args.execute:
            report = {
                "run_root": str(run_root),
                "conditions": [
                    plan_citbench_pilot_condition(
                        cases,
                        backend=backend,
                        model=model,
                        run_root=run_root,
                        sdk_variant=args.sdk_variant,
                    )
                    for backend, model in conditions
                ],
                "execute": False,
                "paid_calls_started": False,
            }
            print(json.dumps(report, ensure_ascii=False, indent=2))
            return 0
        _load_project_config()
        summaries = [
            run_citbench_pilot_condition(
                cases,
                backend=backend,
                model=model,
                base_url=_base_url(args.base_url),
                api_key=_api_key(),
                run_root=run_root,
                workers=args.workers,
                timeout_sec=args.timeout_sec,
                model_call_limit=args.model_call_limit,
                context_window=args.context_window,
                max_new_tasks=args.max_new_tasks,
                sdk_variant=args.sdk_variant,
                retry_infrastructure=args.retry_infrastructure,
            )
            for backend, model in conditions
        ]
        print(json.dumps(summaries, ensure_ascii=False, indent=2))
        return 0 if all(not row["halted_on_infrastructure_failure"] for row in summaries) else 2

    if args.command == "score":
        reports = []
        for backend in _selected(args.backend, args.all_backends, BACKENDS, "backend"):
            for model in _selected(args.model, args.all_models, SHEETCOPILOT_MODELS, "model"):
                reports.append(
                    score_citbench_pilot_condition(
                        args.dataset_root,
                        condition_root(args.run_root, backend, model),
                    )
                )
        print(json.dumps(reports, ensure_ascii=False, indent=2))
        return 0
    raise SystemExit(f"Unsupported command: {args.command}")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Low-cost, non-paper CITBench-style pilot")
    commands = parser.add_subparsers(dest="command", required=True)
    build = commands.add_parser("build")
    build.add_argument("--source-root", type=Path, default=default_source_root())
    build.add_argument("--dataset-root", type=Path, default=default_dataset_root())

    for name in ("plan", "run"):
        command = commands.add_parser(name)
        _selection_args(command)
        _condition_args(command)
        command.add_argument("--output-root", type=Path, default=default_output_root())
        command.add_argument("--run-id", required=name == "plan")
        command.add_argument("--sdk-variant", choices=SDK_VARIANTS, default="original")
        if name == "run":
            command.add_argument("--execute", action="store_true")
            command.add_argument("--base-url")
            command.add_argument("--workers", type=int, default=1)
            command.add_argument("--timeout-sec", type=int, default=1200)
            command.add_argument("--model-call-limit", type=int, default=50)
            command.add_argument(
                "--context-window",
                type=int,
                default=int(os.getenv("TABLEFLOW_BENCH_CONTEXT_WINDOW", "200000")),
            )
            command.add_argument("--max-new-tasks", type=int)
            command.add_argument("--retry-infrastructure", action="store_true")

    score = commands.add_parser("score")
    score.add_argument("--dataset-root", type=Path, default=default_dataset_root())
    score.add_argument("--run-root", type=Path, required=True)
    _condition_args(score)
    return parser


def _selection_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--dataset-root", type=Path, default=default_dataset_root())
    parser.add_argument("--task", action="append")
    parser.add_argument("--limit", type=int)
    parser.add_argument("--all-tasks", action="store_true")


def _condition_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--backend", action="append", choices=BACKENDS)
    parser.add_argument("--all-backends", action="store_true")
    parser.add_argument("--model", action="append", help="Provider model identifier; repeatable")
    parser.add_argument("--all-models", action="store_true")


def _selected(
    values: list[str] | None,
    use_all: bool,
    choices: tuple[str, ...],
    label: str,
) -> tuple[str, ...]:
    if use_all and values:
        raise SystemExit(f"Use either --{label} or --all-{label}s")
    if use_all:
        return choices
    if not values:
        raise SystemExit(f"Select --{label} or --all-{label}s")
    return tuple(dict.fromkeys(values))


def _load_project_config() -> None:
    import tableflow  # noqa: F401


def _base_url(argument: str | None) -> str:
    value = (
        argument
        or os.getenv("TABLEFLOW_BENCH_BASE_URL")
        or os.getenv("DF_LAB_API_URL")
        or os.getenv("DF_API_URL")
    )
    if not value:
        raise SystemExit("No base URL configured")
    return str(value).rstrip("/")


def _api_key() -> str:
    value = (
        os.getenv("TABLEFLOW_BENCH_API_KEY")
        or os.getenv("DF_LAB_API_KEY")
        or os.getenv("DF_API_KEY")
    )
    if not value:
        raise SystemExit("No API key configured")
    return str(value)


if __name__ == "__main__":
    raise SystemExit(main())
