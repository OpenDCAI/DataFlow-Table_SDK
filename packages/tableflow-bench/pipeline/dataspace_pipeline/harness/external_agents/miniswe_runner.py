#!/usr/bin/env python3
"""Run mini-SWE-agent's default bash-only loop on one task payload."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

MARKER = "__RESULT__"

SYSTEM_TEMPLATE = (
    "You are a helpful assistant that can interact with a computer. "
    "Every response must contain exactly one bash tool call that makes progress "
    "on the task."
)

INSTANCE_TEMPLATE = """{{task}}

You are operating inside the task workspace. The input files are under
`context/` (csv/, json/, db/, doc/, knowledge.md may exist). Work only with
these local files; do not access the network.

Deliverable: `prediction.csv` in the current working directory — a rectangular
UTF-8 CSV with a header row and ALL result rows (not a sample).

When the file is complete, verify it with code, then finish by running exactly:
`echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT`
Do not combine that command with any other command."""


def collect_usage(agent) -> dict:
    usage = {"input_tokens": 0, "output_tokens": 0, "model_calls": 0}
    for message in getattr(agent, "messages", []) or []:
        extra = message.get("extra") or {}
        response = extra.get("response") or {}
        u = response.get("usage") or {}
        inp = u.get("prompt_tokens") or u.get("input_tokens") or 0
        out = u.get("completion_tokens") or u.get("output_tokens") or 0
        if isinstance(inp, (int, float)):
            usage["input_tokens"] += int(inp)
        if isinstance(out, (int, float)):
            usage["output_tokens"] += int(out)
    usage["model_calls"] = int(getattr(agent, "n_calls", 0) or 0)
    return usage


def main() -> None:
    payload = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    workspace = Path(payload["workspace"])
    run_dir = workspace.parent
    result = {"usage": {}, "error": "", "infra": False}
    try:
        from minisweagent.agents.default import DefaultAgent
        from minisweagent.environments.local import LocalEnvironment
        from minisweagent.models.litellm_model import LitellmModel

        model = LitellmModel(
            model_name=f"openai/{payload['model']}",
            model_kwargs={
                "api_base": payload["base_url"],
                "api_key": os.environ["DF_API_KEY"],
                "temperature": 0.0,
                "max_tokens": 8192,
                "timeout": 600,
            },
            cost_tracking="ignore_errors",
        )
        env = LocalEnvironment(cwd=str(workspace), timeout=600)
        agent = DefaultAgent(
            model=model,
            env=env,
            system_template=SYSTEM_TEMPLATE,
            instance_template=INSTANCE_TEMPLATE,
            step_limit=int(payload.get("step_limit") or 60),
            cost_limit=0.0,
            wall_time_limit_seconds=5100,
            output_path=run_dir / "trajectory.json",
        )
        exit_info = agent.run(task=payload["prompt"])
        result["exit_status"] = (exit_info or {}).get("exit_status", "")
        result["submission_tail"] = str((exit_info or {}).get("submission") or "")[-400:]
        result["usage"] = collect_usage(agent)
        agent.save(run_dir / "trajectory.json")
    except Exception as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"[:800]
        text = result["error"].lower()
        result["infra"] = any(
            token in text
            for token in (
                "401", "403", "429", "500", "502", "503", "504", "invalid token",
                "unauthorized", "rate limit", "connection", "timeout", "timed out",
                "model_not_found", "no available channel",
            )
        )
    print(MARKER + json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
