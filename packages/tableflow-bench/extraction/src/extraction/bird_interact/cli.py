"""CLI for sampling, validating, and reporting BIRD-INTERACT experiments."""

from __future__ import annotations

import argparse
import json
import os

from .adapters import (
    ClaudeCodeAdapter,
    CodexAdapter,
    NativeClaudeCodeAdapter,
    NativeCodexAdapter,
    OurAdapter,
)
from .execution import run_manifest
from .metrics import load_records, summarize, write_summary
from .models import RunPricing
from .preflight import run_preflight, write_preflight
from .report import render_markdown, write_markdown
from .replicates import render_replicate_markdown, summarize_replicates
from .runner import BirdRunner
from .sampling import (
    create_sample_manifest,
    write_manifest,
)
from .services import BirdServiceClient, BirdServiceUrls


def _pricing_from_args(args: argparse.Namespace) -> RunPricing | None:
    if args.input_price is None or args.output_price is None:
        return None
    return RunPricing(
        input_per_million=args.input_price,
        output_per_million=args.output_price,
        cached_input_per_million=args.cached_input_price or 0.0,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="TableFlow BIRD-INTERACT evaluation tooling")
    subparsers = parser.add_subparsers(dest="command", required=True)

    sample = subparsers.add_parser("sample", help="Create a deterministic data-free task manifest")
    sample.add_argument("--data", required=True)
    sample.add_argument("--mode", choices=["a-interact", "c-interact"], required=True)
    sample.add_argument("--count", type=int, default=150)
    sample.add_argument("--seed", type=int, default=20260810)
    sample.add_argument("--output", required=True)

    preflight = subparsers.add_parser("preflight", help="Validate local data and official BIRD services")
    preflight.add_argument("--data", required=True)
    preflight.add_argument("--mode", choices=["a-interact", "c-interact"], required=True)
    preflight.add_argument("--backend", choices=["our", "claude-code", "codex"], required=True)
    preflight.add_argument("--output", required=True)
    preflight.add_argument("--db-service")
    preflight.add_argument("--user-service")
    preflight.add_argument("--system-service")
    preflight.add_argument("--model", default=os.getenv("BIRD_MODEL"))
    preflight.add_argument("--expected-model", default="claude-sonnet-5")
    preflight.add_argument(
        "--skip-user-simulator-probe",
        action="store_true",
        help="Skip the one-call official user-simulator readiness probe after it has already passed for this run.",
    )

    run = subparsers.add_parser("run", help="Run one resumable backend/mode manifest")
    run.add_argument("--data", required=True)
    run.add_argument(
        "--manifest-data",
        help="Public JSONL whose SHA-256 is locked in the manifest; defaults to --data.",
    )

    run.add_argument("--manifest", required=True)
    run.add_argument("--mode", choices=["a-interact", "c-interact"], required=True)
    run.add_argument("--backend", choices=["our", "claude-code", "codex"], required=True)
    run.add_argument("--output", required=True)
    run.add_argument("--model", default=os.getenv("BIRD_MODEL", "claude-sonnet-5"))
    run.add_argument("--api-base", default=os.getenv("BIRD_API_BASE") or os.getenv("OPENAI_API_BASE"))
    run.add_argument("--api-key-env", default="BIRD_API_KEY")
    run.add_argument(
        "--cli-agent-mode",
        choices=["action-json", "native-mcp"],
        default=os.getenv("BIRD_CLI_AGENT_MODE", "action-json"),
        help="Evaluate external CLIs through one-action JSON or their native MCP tool loop.",
    )
    run.add_argument("--db-service", default="http://127.0.0.1:6002")
    run.add_argument("--user-service", default="http://127.0.0.1:6001")
    run.add_argument("--run-id")
    run.add_argument(
        "--task-timeout-seconds",
        type=float,
        default=float(os.getenv("BIRD_TASK_TIMEOUT_SECONDS", "0") or 0),
        help="Optional total wall-clock budget for one backend-task; 0 disables it.",
    )
    run.add_argument(
        "--max-actions",
        type=int,
        default=40,
        help="Maximum official BIRD actions per backend-task.",
    )
    run.add_argument("--limit", type=int)
    run.add_argument(
        "--task-id",
        action="append",
        help="Run a named subset from the locked manifest; repeat for each task ID.",
    )
    run.add_argument("--resume", action="store_true")
    run.add_argument("--allow-missing-usage", action="store_true")
    run.add_argument(
        "--clarification-policy",
        choices=["adaptive", "disabled"],
        default="adaptive",
        help="Expose BIRD ask_user to Our only when the evaluation profile permits it.",
    )
    run.add_argument(
        "--our-join-evidence-repair",
        action="store_true",
        help=(
            "Experimental: add public DDL-declared foreign-key evidence to Our's "
            "repair packet after a rejected submission."
        ),
    )
    run.add_argument(
        "--our-direct-debug-repair",
        action="store_true",
        help=(
            "Experimental: after a generic rejected c-interact submission, reserve "
            "the final correction for a direct SQL rewrite instead of forcing ask_user."
        ),
    )
    run.add_argument(
        "--our-grounded-query-spec",
        action="store_true",
        help=(
            "Experimental: plan a public-evidence QuerySpec before SQL generation "
            "and preserve accepted output fields for explicitly additive follow-ups."
        ),
    )

    report = subparsers.add_parser("summarize", help="Aggregate JSONL records and render a Markdown report")
    report.add_argument("--records", nargs="+", required=True)
    report.add_argument("--summary-output", required=True)
    report.add_argument("--report-output", required=True)
    report.add_argument("--input-price", type=float)
    report.add_argument("--output-price", type=float)
    report.add_argument("--cached-input-price", type=float, default=0.0)

    replicates = subparsers.add_parser(
        "summarize-replicates",
        help="Aggregate three independent BIRD runs without collapsing replicates.",
    )
    replicates.add_argument("--records", nargs="+", required=True)
    replicates.add_argument("--summary-output", required=True)
    replicates.add_argument("--report-output", required=True)
    replicates.add_argument("--expected-replicates", type=int, default=3)
    replicates.add_argument("--expected-task-count", type=int, default=300)
    replicates.add_argument("--input-price", type=float)
    replicates.add_argument("--output-price", type=float)
    replicates.add_argument("--cached-input-price", type=float, default=0.0)

    args = parser.parse_args()
    if args.command == "sample":
        write_manifest(
            create_sample_manifest(args.data, mode=args.mode, count=args.count, seed=args.seed),
            args.output,
        )
        return
    if args.command == "oneshot-sample":
        write_manifest(
            create_oneshot_readonly_manifest(
                args.data, count=args.count, seed=args.seed
            ),
            args.output,
        )
        return
    if args.command == "preflight":
        services = {
            name: url
            for name, url in {
                "db_service": args.db_service,
                "user_service": args.user_service,
                "system_service": args.system_service,
            }.items()
            if url
        }
        report_data = run_preflight(
            data_path=args.data,
            mode=args.mode,
            backend=args.backend,
            service_urls=services,
            model=args.model,
            expected_model=args.expected_model,
            verify_user_simulator=not args.skip_user_simulator_probe,
        )
        write_preflight(report_data, args.output)
        if not report_data.passed:
            raise SystemExit("Preflight failed; inspect the JSON report before running model calls.")
        return

    if args.command == "run":
        api_key = os.getenv(args.api_key_env) or os.getenv("OPENAI_API_KEY")
        if not api_key:
            raise SystemExit(
                f"Missing API key in {args.api_key_env!r} or OPENAI_API_KEY."
            )
        adapter_args = {
            "model": args.model,
            "api_base": args.api_base,
            "api_key": api_key,
        }
        if args.backend == "our":
            agent = OurAdapter(
                **adapter_args,
                join_evidence_repair=args.our_join_evidence_repair,
                direct_debug_repair=args.our_direct_debug_repair,
                grounded_query_spec=args.our_grounded_query_spec,
            )
        elif args.backend == "claude-code":
            agent = (
                NativeClaudeCodeAdapter(**adapter_args)
                if args.cli_agent_mode == "native-mcp"
                else ClaudeCodeAdapter(**adapter_args)
            )
        else:
            agent = (
                NativeCodexAdapter(**adapter_args)
                if args.cli_agent_mode == "native-mcp"
                else CodexAdapter(**adapter_args)
            )
        client = BirdServiceClient(
            BirdServiceUrls(
                database=args.db_service,
                user_simulator=args.user_service,
            )
        )
        records = run_manifest(
            data_path=args.data,
            manifest_data_path=args.manifest_data,
            manifest_path=args.manifest,
            output_path=args.output,
            mode=args.mode,
            agent=agent,
            runner=BirdRunner(
                client=client,
                clarification_policy=args.clarification_policy,
                max_actions=args.max_actions,
                task_timeout_seconds=(
                    args.task_timeout_seconds if args.task_timeout_seconds > 0 else None
                ),
            ),
            resume=args.resume,
            limit=args.limit,
            task_ids=args.task_id,
            run_id=args.run_id,
            require_usage=not args.allow_missing_usage,
        )
        print(json.dumps({"completed": len(records), "output": args.output}))
        return

    if args.command == "summarize-replicates":
        pricing = _pricing_from_args(args)
        summary = summarize_replicates(
            load_records(args.records),
            expected_replicates=args.expected_replicates,
            expected_task_count=args.expected_task_count,
            pricing=pricing,
        )
        write_summary(summary, args.summary_output)
        write_markdown(render_replicate_markdown(summary), args.report_output)
        return


    pricing = _pricing_from_args(args)
    summary = summarize(load_records(args.records), pricing)
    write_summary(summary, args.summary_output)
    formula = (
        "(input_tokens * input_price + output_tokens * output_price + cached_input_tokens * cached_input_price) / 1,000,000"
        if pricing
        else "not configured; report raw token totals only"
    )
    write_markdown(render_markdown(summary, pricing_formula=formula), args.report_output)


if __name__ == "__main__":
    main()
