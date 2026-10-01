"""Command-line entrypoint for Spider 2.0 DBT preflight."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

from .preflight import run_preflight, write_preflight
from .runner import (
    OurDbtGenerator,
    claude_code_generator,
    codex_generator,
    run_tasks,
    write_submission_metadata,
)


def main() -> None:
    parser = argparse.ArgumentParser(description="Spider 2.0 DBT public-resource preflight")
    parser.add_argument("--root", required=True, help="Local official spider2-dbt directory")
    parser.add_argument("--dbt-executable", default="dbt")
    parser.add_argument("--parse-count", type=int, default=0)
    parser.add_argument(
        "--require-local-database",
        action="store_true",
        help="Fail if any selected public task lacks its local DuckDB source database.",
    )
    parser.add_argument("--output", required=True)
    parser.add_argument(
        "--preflight-output",
        help="Optional standalone preflight-report path. Required for a DBT run if --output is the run JSONL.",
    )
    parser.add_argument("--backend", choices=["our", "claude-code", "codex"])
    parser.add_argument("--model")
    parser.add_argument("--api-base", default=os.getenv("SPIDER2_DBT_API_BASE") or os.getenv("BIRD_API_BASE"))
    parser.add_argument("--api-key-env", default="SPIDER2_DBT_API_KEY")
    parser.add_argument("--run-id")
    parser.add_argument("--submission-dir")
    parser.add_argument("--task-id", action="append", help="Run only these public task IDs.")
    parser.add_argument("--resume", action="store_true")
    parser.add_argument(
        "--max-infra-retries",
        type=int,
        default=2,
        help="Maximum retries after the first infrastructure failure for one task.",
    )
    parser.add_argument(
        "--retry-headless-timeouts",
        action="store_true",
        help="Retry recorded external CLI timeouts as infrastructure incidents. Use only for a documented provider-capacity event.",
    )
    parser.add_argument("--max-turns", type=int, default=20)
    parser.add_argument(
        "--our-max-output-tokens", type=int, default=2400,
        help="Maximum output tokens for one Our project-action request; zero omits max_tokens from the provider request.",
    )
    parser.add_argument(
        "--our-disable-provider-json-mode", action="store_true",
        help="Do not send response_format=json_object. The local action parser and allowlist remain strict.",
    )
    parser.add_argument(
        "--completion-grace-turns", type=int, default=0,
        help="Optional Our-only finish grace. Keep zero for a strict shared step limit.",
    )
    parser.add_argument("--request-timeout-seconds", type=float, default=180.0)
    parser.add_argument(
        "--task-timeout-seconds", type=float, default=0.0,
        help="Optional Our-only infrastructure watchdog. Zero disables the task-wide wall clock; model work remains capped by --max-turns.",
    )
    parser.add_argument("--transport-retries", type=int, default=2)
    parser.add_argument(
        "--headless-timeout-seconds", type=float, default=1800.0,
        help="Infrastructure watchdog for a hung external CLI. Model-quality work is capped by --max-turns in the localhost bridge.",
    )
    parser.add_argument(
        "--our-agent-mode",
        choices=["legacy_json", "project_actions", "native_tools"],
        default="project_actions",
        help="Our-only project-agent protocol. project_actions exposes the full bounded project tool surface over the gateway-compatible JSON protocol.",
    )
    args = parser.parse_args()
    report = run_preflight(
        spider2_dbt_root=args.root,
        dbt_executable=args.dbt_executable,
        parse_count=args.parse_count,
        require_local_database=args.require_local_database,
    )
    preflight_output = args.preflight_output or args.output
    if args.backend and not args.preflight_output:
        preflight_output = str(Path(args.output).with_name("preflight.json"))
    write_preflight(report, preflight_output)
    print(json.dumps({"passed": report.passed, "task_count": report.task_count, "output": preflight_output}))
    if not report.passed:
        raise SystemExit("Spider2-DBT preflight failed; inspect the report before model calls.")
    if not args.backend:
        return
    if not args.model or not args.run_id or not args.submission_dir:
        raise SystemExit("DBT runs require --model, --run-id, and --submission-dir.")
    api_key = os.getenv(args.api_key_env) or os.getenv("BIRD_API_KEY") or os.getenv("OPENAI_API_KEY")
    if not args.api_base or not api_key:
        raise SystemExit("Set SPIDER2_DBT_API_BASE and SPIDER2_DBT_API_KEY before starting a DBT agent run.")
    if args.backend == "our":
        our_api_base = os.getenv("SPIDER2_DBT_OUR_API_BASE") or args.api_base
        generator = OurDbtGenerator(
            model=args.model, api_base=our_api_base, api_key=api_key,
            dbt_executable=args.dbt_executable, max_turns=args.max_turns,
            max_action_tokens=args.our_max_output_tokens or None,
            provider_json_mode=not args.our_disable_provider_json_mode,
            completion_grace_turns=args.completion_grace_turns,
            request_timeout_seconds=args.request_timeout_seconds,
            task_timeout_seconds=args.task_timeout_seconds if args.task_timeout_seconds > 0 else None,
            transport_retries=args.transport_retries,
            agent_mode=args.our_agent_mode,
        )
    elif args.backend == "claude-code":
        generator = claude_code_generator(
            model=args.model, api_base=args.api_base, api_key=api_key,
            dbt_executable=args.dbt_executable,
            timeout_seconds=args.headless_timeout_seconds,
            max_turns=args.max_turns,
        )
    else:
        generator = codex_generator(
            model=args.model, api_base=args.api_base, api_key=api_key,
            dbt_executable=args.dbt_executable,
            timeout_seconds=args.headless_timeout_seconds,
            max_turns=args.max_turns,
        )
    selected = args.task_id or report.local_task_ids
    records = run_tasks(
        data_path=Path(args.root) / "examples" / "spider2-dbt.jsonl",
        spider2_dbt_root=args.root,
        task_ids=selected,
        generator=generator,
        output_path=args.output,
        run_id=args.run_id,
        submission_dir=args.submission_dir,
        resume=args.resume,
        max_infra_retries=args.max_infra_retries,
        retryable_agent_error_fragments=("timed out after",) if args.retry_headless_timeouts else (),
    )
    metadata = write_submission_metadata(records, args.submission_dir)
    print(json.dumps({"completed": len(records), "output": args.output, "submission_metadata": str(metadata)}))


if __name__ == "__main__":
    main()
