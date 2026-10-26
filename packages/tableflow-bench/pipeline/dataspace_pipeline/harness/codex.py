"""Codex harness: headless `codex exec` through a local Responses→Chat bridge.

Codex >= 0.135 only accepts wire_api="responses" for custom providers, but the
zcloud gateway does not implement the Responses API. We therefore run a tiny
local bridge (codex_bridge.py) that translates Responses SSE ↔ chat/completions
SSE, and point codex at it. The bridge also keeps a token-usage ledger which
this harness reads after each task for cost accounting.

Notes validated on this machine:
- Codex 0.147.0 (pinned by the user) works through the bridge.
- The system HTTP proxy (127.0.0.1:7890) must be bypassed for localhost, hence
  NO_PROXY is set for the codex process.
"""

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
    TASK_TIMEOUT_SEC,
)
from ..task_sampling import TaskPaths, build_task_prompt
from .base import HarnessResult, InfraFailure
from .claude_code import _looks_infra

BRIDGE_PORT = 18099


def ensure_bridge() -> None:
    """Start the local bridge if not already listening."""
    import socket

    probe = socket.socket()
    probe.settimeout(1)
    try:
        probe.connect(("127.0.0.1", BRIDGE_PORT))
        return
    except OSError:
        pass
    finally:
        probe.close()

    here = Path(__file__).resolve().parent
    env = os.environ.copy()
    env["DS_BRIDGE_UPSTREAM"] = GATEWAY_BASE_URL.rstrip("/") + "/chat/completions"
    log_dir = here.parent.parent / "runs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log = open(log_dir / "codex_bridge.log", "ab")
    subprocess.Popen(
        [sys.executable, str(here.parent / "codex_bridge.py")],
        env=env,
        stdout=log,
        stderr=log,
        start_new_session=True,
    )
    for _ in range(20):
        time.sleep(0.5)
        probe = socket.socket()
        probe.settimeout(1)
        try:
            probe.connect(("127.0.0.1", BRIDGE_PORT))
            return
        except OSError:
            continue
        finally:
            probe.close()
    raise RuntimeError("codex bridge failed to start")


def bridge_usage() -> dict:
    import urllib.request

    try:
        with urllib.request.urlopen(
            f"http://127.0.0.1:{BRIDGE_PORT}/_usage", timeout=5
        ) as r:
            return json.loads(r.read())
    except Exception:
        return {}


class CodexHarness:
    system = "codex"

    def run(self, task: TaskPaths, work_root: Path) -> HarnessResult:
        # Direct gateway wire: the gateway natively serves /v1/responses.
        # The local bridge existed for the old chat/completions-only endpoint
        # and breaks tool calling for OpenAI-family models (gpt-5.6-terra
        # emits "to=functions.exec" as text through it and never executes).

        run_dir = work_root / task.task_id
        if run_dir.exists():
            shutil.rmtree(run_dir)
        workspace = run_dir / "workspace"
        workspace.mkdir(parents=True)
        codex_home = (run_dir / "codex_home").resolve()
        codex_home.mkdir()
        (codex_home / "config.toml").write_text(
            f'model = "{MODEL_NAME}"\n'
            'model_provider = "zcloud"\n\n'
            "[model_providers.zcloud]\n"
            'name = "zcloud"\n'
            f'base_url = "{GATEWAY_BASE_URL}"\n'
            'env_key = "ZCLOUD_API_KEY"\n'
            'wire_api = "responses"\n',
            encoding="utf-8",
        )

        shutil.copytree(task.context_dir, workspace / "context")

        prompt = build_task_prompt(task).replace(
            "in the current working directory (the task workspace)",
            "in the `context/` directory of the current working directory",
        )
        env = os.environ.copy()
        env.update(
            {
                "CODEX_HOME": str(codex_home),
                "ZCLOUD_API_KEY": GATEWAY_API_KEY,
                "RUST_LOG": "error",
                "NO_PROXY": "127.0.0.1,localhost",
                "no_proxy": "127.0.0.1,localhost",
            }
        )
        cmd = [
            "codex",
            "exec",
            "--skip-git-repo-check",
            "--sandbox", "workspace-write",
            "--color", "never",
            "-C", str(workspace.resolve()),
            prompt,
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
            raise InfraFailure(f"codex CLI infra failure: {combined[:800]}")

        # Token usage: the codex CLI prints its own per-process total
        # ("tokens used N") on stderr — exact per-task, concurrency-safe.
        # The bridge ledger delta is only a cross-check (overlaps under
        # concurrency), so it is recorded but not used for billing.
        usage: dict = {}
        _lines = proc.stderr.splitlines() + proc.stdout.splitlines()
        for i, line in enumerate(_lines):
            low = line.strip().lower()
            if "tokens used" not in low:
                continue
            # Format is two lines: "tokens used" then the number on the next
            # non-empty line (may also appear inline on some versions).
            candidates = [line] + _lines[i + 1:i + 3]
            digits = ""
            for cand in candidates:
                cand_digits = "".join(ch for ch in cand if ch.isdigit())
                if cand_digits and "tokens" not in cand.lower():
                    digits = cand_digits
                    break
            if digits:
                total_tokens = int(digits)
                # chat/completions on this gateway has no prompt caching
                # (measured); output share is ~0.4% of tokens. Split with
                # the measured global ratio for cost math.
                usage = {
                    "prompt_tokens": int(total_tokens * 0.996),
                    "completion_tokens": total_tokens - int(total_tokens * 0.996),
                }
                usage["total_cost_usd"] = round(
                    usage["prompt_tokens"] * 3.0 / 1e6
                    + usage["completion_tokens"] * 15.0 / 1e6, 6,
                )
                break
        after = bridge_usage()
        if before.get("total") and after.get("total"):
            usage.setdefault("ledger_delta_prompt", after["total"]["prompt_tokens"] - before["total"]["prompt_tokens"])

        prediction = workspace / "prediction.csv"
        ok = prediction.is_file() and prediction.stat().st_size > 0
        if ok:
            shutil.copyfile(prediction, run_dir / "prediction.csv")

        return HarnessResult(
            task_id=task.task_id,
            system=self.system,
            ok=ok,
            prediction_csv=str(run_dir / "prediction.csv") if ok else "",
            error="" if ok else f"no prediction.csv; rc={proc.returncode}; tail={combined[-500:]}",
            productive_time_sec=elapsed,
            wall_time_sec=elapsed,
            usage=usage,
            details={"returncode": proc.returncode},
        )
