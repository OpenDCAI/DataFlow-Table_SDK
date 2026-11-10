"""CLI for Spider 2.0-Lite preparation; it deliberately performs no model calls."""

from __future__ import annotations

import argparse
import json
import os

from .execution import execute_tasks
from .preflight import run_preflight, write_preflight
from .runner import (
    OurSQLGenerator,
    claude_code_generator,
    codex_generator,
    load_manifest_task_ids,
    run_tasks,
)
from .sampling import create_filtered_manifest, create_manifest, load_tasks, write_manifest
from .summary import load_official_scores, load_records as load_run_records, summarize_replicates, write_summary


def main() -> None:
    parser = argparse.ArgumentParser(description="TableFlow Spider 2.0-Lite evaluation preparation")
    commands = parser.add_subparsers(dest="command", required=True)
    sample = commands.add_parser("sample", help="Create a deterministic data-free task manifest")
    sample.add_argument("--data", required=True)
    sample.add_argument("--count", type=int, default=547)
    sample.add_argument("--seed", type=int, default=20260823)
    sample.add_argument("--output", required=True)
    subset = commands.add_parser("subset", help="Create a deterministic, data-free dialect subset manifest")
    subset.add_argument("--data", required=True)
    subset.add_argument("--dialect", action="append", choices=["bigquery", "sqlite", "snowflake"], required=True)
    subset.add_argument("--count", type=int)
    subset.add_argument(
        "--stratum-count",
        action="append",
        default=[],
        help="Optional dialect=count quota; repeat once per requested dialect.",
    )
    subset.add_argument("--seed", type=int, default=20260823)
    subset.add_argument("--output", required=True)
    preflight = commands.add_parser("preflight", help="Validate public resources and official execution prerequisites")
    preflight.add_argument("--data", required=True)
    preflight.add_argument("--manifest", required=True)
    preflight.add_argument("--spider-root", required=True)
    preflight.add_argument("--bigquery-credential")
    preflight.add_argument("--snowflake-credential")
    preflight.add_argument("--output", required=True)
    run = commands.add_parser("run", help="Generate resumable SQL submissions from public Spider resources")
    run.add_argument("--data", required=True)
    run.add_argument("--manifest", required=True)
    run.add_argument("--spider-root", required=True)
    run.add_argument("--backend", choices=["our", "claude-code", "codex"], required=True)
    run.add_argument("--model", required=True)
    run.add_argument("--api-base", default=os.getenv("SPIDER2_API_BASE") or os.getenv("BIRD_API_BASE"))
    run.add_argument("--api-key-env", default="SPIDER2_API_KEY")
    run.add_argument("--run-id", required=True)
    run.add_argument("--output", required=True)
    run.add_argument("--sql-directory", required=True)
    run.add_argument("--task-id", action="append", help="Run a named subset from the locked manifest.")
    run.add_argument("--resume", action="store_true")
    execute = commands.add_parser("execute", help="Execute generated SQL into scorer-ready CSV files")
    execute.add_argument("--data", required=True)
    execute.add_argument("--manifest", required=True)
    execute.add_argument("--spider-root", required=True)
    execute.add_argument("--sql-directory", required=True)
    execute.add_argument("--csv-directory", required=True)
    execute.add_argument("--output", required=True)
    execute.add_argument("--bigquery-credential", default=os.getenv("SPIDER2_BIGQUERY_CREDENTIAL"))
    execute.add_argument("--snowflake-credential", default=os.getenv("SPIDER2_SNOWFLAKE_CREDENTIAL"))
    execute.add_argument("--task-id", action="append", help="Execute a named subset from the locked manifest.")
    execute.add_argument("--resume", action="store_true")
    summarize = commands.add_parser("summarize", help="Aggregate repeated generation records and official CSV scores")
    summarize.add_argument("--records", nargs="+", required=True)
    summarize.add_argument("--official-score", nargs="*", default=[])
    summarize.add_argument("--output", required=True)
    summarize.add_argument("--expected-replicates", type=int, default=3)
    summarize.add_argument("--expected-task-count", type=int, default=547)
    summarize.add_argument("--input-price", type=float)
    summarize.add_argument("--output-price", type=float)
    summarize.add_argument("--cached-input-price", type=float, default=0.0)
    args = parser.parse_args()
    if args.command == "sample":
        manifest = create_manifest(
            load_tasks(args.data), count=args.count, seed=args.seed, dataset_path=args.data
        )
        write_manifest(manifest, args.output)
        return
    if args.command == "subset":
        quotas = {}
        for raw in args.stratum_count:
            dialect, separator, count = raw.partition("=")
            if not separator or dialect not in {"bigquery", "sqlite", "snowflake"}:
                raise SystemExit(f"Invalid --stratum-count {raw!r}; use dialect=count.")
            try:
                quotas[dialect] = int(count)
            except ValueError as exc:
                raise SystemExit(f"Invalid --stratum-count {raw!r}; count must be an integer.") from exc
        manifest = create_filtered_manifest(
            load_tasks(args.data),
            dialects=args.dialect,
            count=args.count,
            seed=args.seed,
            dataset_path=args.data,
            stratum_counts=quotas or None,
        )
        write_manifest(manifest, args.output)
        return
    if args.command == "preflight":
        report = run_preflight(
            data_path=args.data,
            manifest_path=args.manifest,
            spider_root=args.spider_root,
            bigquery_credential=args.bigquery_credential,
            snowflake_credential=args.snowflake_credential,
        )
        write_preflight(report, args.output)
        print(json.dumps({"passed": report.passed, "output": args.output}))
        if not report.passed:
            raise SystemExit("Spider preflight failed; resolve the JSON report before any model call.")
        return

    if args.command == "execute":
        manifest_task_ids = load_manifest_task_ids(args.manifest, data_path=args.data)
        task_ids = args.task_id or manifest_task_ids
        unknown = sorted(set(task_ids).difference(manifest_task_ids))
        if unknown:
            raise SystemExit(f"Requested task IDs are not in the locked manifest: {unknown[:3]}")
        records = execute_tasks(
            data_path=args.data,
            spider_root=args.spider_root,
            task_ids=task_ids,
            sql_directory=args.sql_directory,
            csv_directory=args.csv_directory,
            output_path=args.output,
            bigquery_credential=args.bigquery_credential,
            snowflake_credential=args.snowflake_credential,
            resume=args.resume,
        )
        print(json.dumps({"completed": len(records), "output": args.output}))
        return

    if args.command == "summarize":
        summary = summarize_replicates(
            load_run_records(args.records),
            official_scores=load_official_scores(args.official_score),
            expected_replicates=args.expected_replicates,
            expected_task_count=args.expected_task_count,
            input_price=args.input_price,
            output_price=args.output_price,
            cached_input_price=args.cached_input_price,
        )
        write_summary(summary, args.output)
        print(json.dumps({"output": args.output}))
        return

    api_key = os.getenv(args.api_key_env) or os.getenv("BIRD_API_KEY") or os.getenv("OPENAI_API_KEY")
    if not args.api_base or not api_key:
        raise SystemExit("Set SPIDER2_API_BASE and SPIDER2_API_KEY (or pass --api-base/--api-key-env) before running.")
    if args.backend == "our":
        generator = OurSQLGenerator(model=args.model, api_base=args.api_base, api_key=api_key)
    elif args.backend == "claude-code":
        generator = claude_code_generator(model=args.model, api_base=args.api_base, api_key=api_key)
    else:
        generator = codex_generator(model=args.model, api_base=args.api_base, api_key=api_key)
    manifest_task_ids = load_manifest_task_ids(args.manifest, data_path=args.data)
    task_ids = args.task_id or manifest_task_ids
    unknown = sorted(set(task_ids).difference(manifest_task_ids))
    if unknown:
        raise SystemExit(f"Requested task IDs are not in the locked manifest: {unknown[:3]}")
    records = run_tasks(
        data_path=args.data,
        spider_root=args.spider_root,
        task_ids=task_ids,
        generator=generator,
        output_path=args.output,
        sql_directory=args.sql_directory,
        run_id=args.run_id,
        resume=args.resume,
    )
    print(json.dumps({"completed": len(records), "output": args.output}))


if __name__ == "__main__":
    main()
