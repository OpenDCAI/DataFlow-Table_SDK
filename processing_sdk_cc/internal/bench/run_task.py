from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

from processing_sdk_cc.internal.config import ProcessingClaudeSDKConfig
from processing_sdk_cc.internal.entry import ProcessingClaudeSDKEntry, ProcessingTask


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
    parser.add_argument(
        "--provider-timeout-sec",
        type=int,
        default=int(os.getenv("DF_PROCESSING_SDK_PROVIDER_TIMEOUT_SEC", "300")),
        help="Wall-clock timeout for one Claude SDK provider query. 0 disables the timeout.",
    )
    parser.add_argument("--provider-retries", type=int, default=int(os.getenv("DF_PROCESSING_SDK_PROVIDER_RETRIES", "2")))
    parser.add_argument(
        "--provider-retry-delay-sec",
        type=float,
        default=float(os.getenv("DF_PROCESSING_SDK_PROVIDER_RETRY_DELAY_SEC", "8")),
    )
    parser.add_argument("--prepass-required", action="store_true", help="Fail the task if an explicit subagent prepass fails.")
    parser.add_argument("--script-replay", action="store_true", help="Enable public-fingerprint script replay.")
    parser.add_argument("--script-replay-library", default=os.getenv("DF_PROCESSING_SDK_SCRIPT_REPLAY_LIBRARY", ""))
    parser.add_argument(
        "--script-replay-only",
        action="store_true",
        help="Validate replay without any provider/model call.",
    )
    parser.add_argument(
        "--public-finalizer-mode",
        choices=["contract_only", "legacy_semantic", "off"],
        default=ProcessingClaudeSDKConfig().public_finalizer_mode,
        help="Use contract_only for general-capability runs; legacy_semantic is historical reproduction only.",
    )
    return parser


def main() -> None:
    args = build_parser().parse_args()
    os.environ["DF_PROCESSING_SDK_PROVIDER_TIMEOUT_SEC"] = str(max(0, int(args.provider_timeout_sec)))
    os.environ["DF_PROCESSING_SDK_PROVIDER_RETRIES"] = str(max(0, int(args.provider_retries)))
    os.environ["DF_PROCESSING_SDK_PROVIDER_RETRY_DELAY_SEC"] = str(max(0.0, float(args.provider_retry_delay_sec)))
    os.environ["DF_PROCESSING_SDK_PREPASS_REQUIRED"] = "1" if args.prepass_required else "0"
    os.environ["DF_PROCESSING_SDK_SCRIPT_REPLAY_ONLY"] = "1" if args.script_replay_only else "0"
    os.environ["DF_PROCESSING_SDK_PUBLIC_FINALIZER_MODE"] = str(args.public_finalizer_mode)
    config = ProcessingClaudeSDKConfig(
        model_name=args.model or ProcessingClaudeSDKConfig().model_name,
        base_url=args.base_url or ProcessingClaudeSDKConfig().base_url,
        api_key=args.api_key or ProcessingClaudeSDKConfig().api_key,
        max_turns=args.max_turns or ProcessingClaudeSDKConfig().max_turns,
        repair_rounds=args.repair_rounds,
        output_root=Path(args.output_dir),
        script_replay_enabled=bool(args.script_replay),
        script_replay_library=Path(args.script_replay_library) if args.script_replay_library else None,
        script_replay_only=bool(args.script_replay_only),
        public_finalizer_mode=str(args.public_finalizer_mode),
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
