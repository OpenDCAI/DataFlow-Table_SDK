"""Claude Code harness: headless `claude -p` on a copied task workspace."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from ..config import (
    GATEWAY_API_KEY,
    GATEWAY_BASE_URL,
    MODEL_NAME,
    REPO_ROOT,
    TASK_TIMEOUT_SEC,
)
from ..task_sampling import TaskPaths, build_task_prompt
from .base import HarnessResult, InfraFailure

# Retryable markers in stderr/stdout (API-side failures, never task merit).
_INFRA_MARKERS = (
    "API Error",
    "Overloaded",
    "rate limit",
    "Rate limit",
    "529",
    "500",
    "502",
    "503",
    "504",
    "401",
    "Unauthorized",
    "Invalid token",
    "invalid token",
    "Connection error",
    "connection error",
    "ECONNRESET",
    "ETIMEDOUT",
    "fetch failed",
    "network",
    "SSL",
    "timed out",
    "timeout",
)


def _looks_infra(text: str) -> bool:
    return any(marker in text for marker in _INFRA_MARKERS)


class ClaudeCodeHarness:
    system = "claude-code"

    def run(self, task: TaskPaths, work_root: Path) -> HarnessResult:
        run_dir = work_root / task.task_id
        if run_dir.exists():
            shutil.rmtree(run_dir)
        workspace = run_dir / "workspace"
        workspace.mkdir(parents=True)
        # Copy the task context into the agent's cwd (read-only source stays intact).
        shutil.copytree(task.context_dir, workspace / "context")

        prompt = build_task_prompt(task).replace(
            "in the current working directory (the task workspace)",
            "in the `context/` directory of the current working directory",
        )
        # Task-local settings override the user's global ~/.claude/settings.json
        # (whose env block otherwise hijacks ANTHROPIC_BASE_URL). Note the CLI
        # appends /v1/messages itself, so the base URL must NOT include /v1.
        #
        # Route through the local OpenAI->Anthropic proxy: the gateway's
        # anthropic-wire channel 503s for non-claude models, while the
        # chat/completions channel serves every model. The proxy forwards the
        # per-request model, so one shared proxy serves the whole matrix.
        sys.path.insert(0, str(REPO_ROOT / "src"))
        from tableflow.core.openai_anthropic_proxy import ensure_local_proxy_running

        os.environ["TABLEFLOW_PROXY_OPENAI_API_BASE"] = GATEWAY_BASE_URL
        os.environ["TABLEFLOW_PROXY_OPENAI_API_KEY"] = GATEWAY_API_KEY
        # The embedded proxy only arms itself when the SDK target is
        # localhost — set it BEFORE ensure_local_proxy_running().
        os.environ["ANTHROPIC_BASE_URL"] = "http://127.0.0.1:18080"
        ensure_local_proxy_running()
        proxy_base = "http://127.0.0.1:18080"
        settings = {
            "env": {
                "ANTHROPIC_BASE_URL": proxy_base,
                "ANTHROPIC_AUTH_TOKEN": GATEWAY_API_KEY,
                "ANTHROPIC_API_KEY": "",
                "ANTHROPIC_MODEL": MODEL_NAME,
                "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
                "DISABLE_TELEMETRY": "1",
            },
            "model": MODEL_NAME,
        }
        settings_path = (run_dir / "claude_settings.json").resolve()
        settings_path.write_text(json.dumps(settings), encoding="utf-8")
        env = os.environ.copy()
        env.pop("ANTHROPIC_BASE_URL", None)
        env.pop("ANTHROPIC_AUTH_TOKEN", None)
        env.pop("ANTHROPIC_API_KEY", None)
        cmd = [
            "claude",
            "-p", prompt,
            "--model", MODEL_NAME,
            "--settings", str(settings_path),
            "--permission-mode", "bypassPermissions",
            "--max-turns", "60",
            "--output-format", "json",
            "--verbose",
        ]
        started = time.monotonic()
        try:
            proc = subprocess.run(
                cmd,
                cwd=workspace,
                env=env,
                capture_output=True,
                text=True,
                timeout=TASK_TIMEOUT_SEC + 120,
            )
        except subprocess.TimeoutExpired:
            return HarnessResult(
                task_id=task.task_id,
                system=self.system,
                ok=False,
                error=f"wall-clock timeout after {TASK_TIMEOUT_SEC}s",
                wall_time_sec=TASK_TIMEOUT_SEC,
                productive_time_sec=TASK_TIMEOUT_SEC,
            )

        elapsed = time.monotonic() - started
        (run_dir / "stdout.log").write_text(proc.stdout, encoding="utf-8", errors="replace")
        (run_dir / "stderr.log").write_text(proc.stderr, encoding="utf-8", errors="replace")

        combined = proc.stdout + "\n" + proc.stderr
        if proc.returncode != 0 and _looks_infra(combined):
            raise InfraFailure(f"claude CLI infra failure: {combined[:800]}")

        usage: dict = {}
        result_text = ""
        num_turns = None
        duration_ms = None
        try:
            parsed = json.loads(proc.stdout)
            events = parsed if isinstance(parsed, list) else [parsed]
            # --verbose emits the full event array; the final "result" event
            # carries usage/turn totals. Also merge per-message usage dicts.
            merged: dict = {}
            for ev in events:
                if not isinstance(ev, dict):
                    continue
                if ev.get("type") == "result":
                    result_text = str(ev.get("result") or "")
                    num_turns = ev.get("num_turns")
                    if isinstance(ev.get("duration_ms"), (int, float)):
                        duration_ms = ev["duration_ms"]
                    if isinstance(ev.get("total_cost_usd"), (int, float)):
                        merged.setdefault("total_cost_usd", ev["total_cost_usd"])
                    if isinstance(ev.get("duration_ms"), (int, float)):
                        merged.setdefault("duration_ms", ev["duration_ms"])
                msg_usage = ev.get("message") and ev["message"].get("usage")
                if isinstance(msg_usage, dict):
                    for key in ("input_tokens", "output_tokens",
                                "cache_creation_input_tokens", "cache_read_input_tokens"):
                        value = msg_usage.get(key)
                        if isinstance(value, (int, float)):
                            merged[key] = merged.get(key, 0) + value
            usage = merged
        except (json.JSONDecodeError, ValueError, AttributeError):
            result_text = proc.stdout[-4000:]

        prediction = workspace / "prediction.csv"
        ok = prediction.is_file() and prediction.stat().st_size > 0
        # Snapshot the prediction before returning.
        if ok:
            shutil.copyfile(prediction, run_dir / "prediction.csv")

        return HarnessResult(
            task_id=task.task_id,
            system=self.system,
            ok=ok,
            prediction_csv=str(run_dir / "prediction.csv") if ok else "",
            error="" if ok else f"no prediction.csv; rc={proc.returncode}; tail={result_text[-500:]}",
            productive_time_sec=duration_ms / 1000.0 if duration_ms else elapsed,
            wall_time_sec=elapsed,
            usage=usage,
            details={
                "returncode": proc.returncode,
                "num_turns": num_turns,
            },
        )
