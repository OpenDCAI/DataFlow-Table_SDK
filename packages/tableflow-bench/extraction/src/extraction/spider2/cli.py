"""CLI for Spider 2.0-Lite preparation; it deliberately performs no model calls."""

from __future__ import annotations

import argparse
import json

from .preflight import run_preflight, write_preflight
from .sampling import create_manifest, load_tasks, write_manifest


def main() -> None:
    parser = argparse.ArgumentParser(description="TableFlow Spider 2.0-Lite evaluation preparation")
    commands = parser.add_subparsers(dest="command", required=True)
    sample = commands.add_parser("sample", help="Create a deterministic data-free task manifest")
    sample.add_argument("--data", required=True)
    sample.add_argument("--count", type=int, default=547)
    sample.add_argument("--seed", type=int, default=20260823)
    sample.add_argument("--output", required=True)
    preflight = commands.add_parser("preflight", help="Validate public resources and official execution prerequisites")
    preflight.add_argument("--data", required=True)
    preflight.add_argument("--manifest", required=True)
    preflight.add_argument("--spider-root", required=True)
    preflight.add_argument("--bigquery-credential")
    preflight.add_argument("--snowflake-credential")
    preflight.add_argument("--output", required=True)
    args = parser.parse_args()
    if args.command == "sample":
        manifest = create_manifest(
            load_tasks(args.data), count=args.count, seed=args.seed, dataset_path=args.data
        )
        write_manifest(manifest, args.output)
        return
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


if __name__ == "__main__":
    main()

