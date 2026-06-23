from __future__ import annotations

import argparse
import json
from pathlib import Path

from tableflow.processing.internal.config import ProcessingClaudeSDKConfig
from tableflow.processing.internal.entry import ProcessingClaudeSDKEntry, ProcessingTask


def _load_task_text(args: argparse.Namespace) -> str:
    if args.task_file:
        return Path(args.task_file).read_text(encoding="utf-8")
    return args.task or ""


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run one multi-agent Claude Agent SDK processing task.")
    parser.add_argument("--task", default="", help="Task objective text.")
    parser.add_argument("--task-file", default="", help="Text file containing the task objective.")
    parser.add_argument("--task-id", default="task")
    parser.add_argument("--input", action="append", required=True, help="Public input file. May be passed multiple times.")
    parser.add_argument("--output-dir", required=True)
    parser.add_argument("--model", default="")
    parser.add_argument("--base-url", default="")
    parser.add_argument("--api-key", default="")
    parser.add_argument("--max-turns", type=int, default=0)
    parser.add_argument("--repair-rounds", type=int, default=1)
    return parser


def main() -> None:
    args = build_parser().parse_args()
    config = ProcessingClaudeSDKConfig(
        model_name=args.model or ProcessingClaudeSDKConfig().model_name,
        base_url=args.base_url or ProcessingClaudeSDKConfig().base_url,
        api_key=args.api_key or ProcessingClaudeSDKConfig().api_key,
        max_turns=args.max_turns or ProcessingClaudeSDKConfig().max_turns,
        repair_rounds=args.repair_rounds,
        output_root=Path(args.output_dir),
    )
    task = ProcessingTask(
        task_id=args.task_id,
        task_objective=_load_task_text(args),
        input_paths=[Path(path) for path in args.input],
        output_dir=Path(args.output_dir),
    )
    result = ProcessingClaudeSDKEntry(config).run_task(task)
    print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
