from __future__ import annotations

import argparse
import json
import os
import shutil
import traceback
from pathlib import Path
from typing import Any

from openpyxl import load_workbook


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run one isolated Our Processing task")
    parser.add_argument("--task-key", required=True)
    parser.add_argument("--objective-file", type=Path, required=True)
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--result-json", type=Path, required=True)
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.result_json.parent.mkdir(parents=True, exist_ok=True)
    base_url = os.getenv("TABLEFLOW_BENCH_BASE_URL", "").strip()
    api_key = os.getenv("TABLEFLOW_BENCH_API_KEY", "").strip()
    if not base_url or not api_key:
        raise SystemExit("TABLEFLOW_BENCH_BASE_URL and TABLEFLOW_BENCH_API_KEY are required")

    os.environ["DF_MODEL"] = args.model
    os.environ["DF_PROCESSING_SDK_MODEL"] = args.model
    os.environ["DF_PROCESSING_SDK_ANALYSIS_MODEL"] = args.model
    os.environ["DF_PROCESSING_SDK_FAST_MODEL"] = args.model
    os.environ["DF_PROCESSING_SDK_NODE_MODEL_ROUTING"] = "0"
    os.environ["DF_PROCESSING_SDK_SCRIPT_REPLAY"] = "0"
    os.environ["DF_PROCESSING_SDK_PUBLIC_FINALIZER_MODE"] = "contract_only"
    os.environ["DF_PROCESSING_SDK_THINKING"] = "1"
    os.environ["DF_PROCESSING_SDK_MAX_THINKING_TOKENS"] = "4096"
    os.environ["DF_PROCESSING_SDK_EFFORT"] = "medium"
    os.environ["DF_CLAUDE_SETTING_SOURCES"] = "none"

    try:
        from tableflow.processing.config import ProcessingClaudeSDKConfig
        from tableflow.processing.entry import (
            OutputArtifactContract,
            ProcessingClaudeSDKEntry,
            ProcessingTask,
        )

        # SDK traces and intermediate candidates are private runtime state.
        # Keep them separate from the public benchmark output and use a short
        # directory name so deeply nested Windows runs do not hit MAX_PATH.
        runtime_root = args.result_json.parent.parent / "r"
        config = ProcessingClaudeSDKConfig(
            model_name=args.model,
            fallback_model=None,
            analysis_model=args.model,
            fast_model=args.model,
            node_model_routing=False,
            api_key=api_key,
            base_url=base_url,
            output_root=runtime_root,
            script_replay_enabled=False,
            script_replay_library=None,
            script_replay_accept_after_exec=False,
            script_replay_only=False,
            public_finalizer_mode="contract_only",
            thinking_enabled=True,
            max_thinking_tokens=4096,
            effort="medium",
        )
        task_objective = args.objective_file.read_text(encoding="utf-8")
        if not task_objective.strip():
            raise ValueError("The public dataset instruction is empty")
        task = ProcessingTask(
            task_id=args.task_key,
            task_objective=task_objective,
            input_paths=[args.input.resolve()],
            output_dir=runtime_root.resolve(),
            default_output_name=args.output.name,
            output_artifact_contract=OutputArtifactContract(kind="workbook"),
        )
        result = ProcessingClaudeSDKEntry(config).run_task(task)
        payload = result.to_dict()
        if not _readable(args.output):
            candidate = _selected_output(payload)
            if candidate is not None:
                shutil.copy2(candidate, args.output)
        args.result_json.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, default=str) + "\n",
            encoding="utf-8",
        )
        return 0
    except Exception as exc:
        args.result_json.write_text(
            json.dumps(
                {
                    "success": False,
                    "error_type": type(exc).__name__,
                    "error": str(exc),
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        traceback.print_exc()
        return 1


def _selected_output(payload: dict[str, Any]) -> Path | None:
    # The current Processing result names the selected public artifacts
    # explicitly.  Prefer that contract over scanning attempt directories so
    # a valid but unselected candidate cannot be published by accident.
    for raw in payload.get("selected_artifacts") or []:
        candidate = Path(str(raw))
        if _readable(candidate):
            return candidate

    attempts = payload.get("attempts") if isinstance(payload.get("attempts"), list) else []
    selected = payload.get("selected_attempt")
    ordered: list[dict[str, Any]] = []
    if isinstance(selected, int):
        ordered.extend(
            item
            for item in attempts
            if isinstance(item, dict) and item.get("attempt_index") == selected
        )
    ordered.extend(
        item for item in reversed(attempts) if isinstance(item, dict) and item not in ordered
    )
    for attempt in ordered:
        execution = (
            attempt.get("execution_result")
            if isinstance(attempt.get("execution_result"), dict)
            else {}
        )
        for value in execution.get("output_files") or []:
            candidate = Path(str(value))
            if _readable(candidate):
                return candidate
        candidate_dir = attempt.get("candidate_output_dir")
        if candidate_dir:
            for candidate in Path(str(candidate_dir)).glob("*.xlsx"):
                if _readable(candidate):
                    return candidate
    return None


def _readable(path: Path) -> bool:
    if not path.is_file() or path.stat().st_size == 0:
        return False
    try:
        workbook = load_workbook(path, read_only=True, data_only=False)
        workbook.close()
        return True
    except Exception:
        return False


if __name__ == "__main__":
    raise SystemExit(main())
