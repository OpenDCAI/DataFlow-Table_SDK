"""Shared plumbing for external-system harnesses.

Each external system runs in an isolated conda environment (its own Python),
inside the same codespace-style task workspace used by the in-house harness:
context files are copied to ``workspace/context`` and the deliverable must be
``workspace/prediction.csv``.

The runner script prints one machine-readable line:
    __RESULT__ {"usage": {...}, "error": "...", "infra": false, ...}
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path

from ..config import GATEWAY_API_KEY, GATEWAY_BASE_URL, MODEL_NAME, TASK_TIMEOUT_SEC
from ..task_sampling import TaskPaths, build_task_prompt
from .base import HarnessResult, InfraFailure

RESULT_MARKER = "__RESULT__"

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
    "insufficient credit",
    "quota exceeded",
    "token quota is not enough",
    "pre_consume_token_quota_failed",
    "token remain quota",
    "model_not_found",
    "No available channel",
    "API Error",
)


def looks_infra(text: str) -> bool:
    return any(marker in text for marker in _INFRA_MARKERS)


def build_external_prompt(task: TaskPaths) -> str:
    """The same task prompt the CLI baselines receive, pointed at context/."""
    prompt = build_task_prompt(task).replace(
        "in the current working directory (the task workspace)",
        "in the `context/` directory of the current working directory",
    )
    lines = [
        prompt,
        "",
        "The `context/` directory may contain csv/, json/, db/ (SQLite) and doc/",
        "subdirectories. If `knowledge.md` is present, use it as the guide that",
        "maps business terms in the question to the right tables/columns.",
        "All paths are relative to the current working directory.",
    ]
    return "\n".join(lines)


def prepare_workspace(task: TaskPaths, work_root: Path) -> tuple[Path, Path]:
    run_dir = (work_root / task.task_id).resolve()
    if run_dir.exists():
        shutil.rmtree(run_dir)
    workspace = run_dir / "workspace"
    workspace.mkdir(parents=True)
    shutil.copytree(task.context_dir, workspace / "context")
    return run_dir, workspace


def file_inventory(workspace: Path, limit: int = 200) -> list[dict[str, object]]:
    root = workspace / "context"
    files = sorted(p for p in root.rglob("*") if p.is_file())
    inventory = []
    for path in files[:limit]:
        inventory.append(
            {
                "path": str(path.relative_to(workspace)),
                "size": path.stat().st_size,
            }
        )
    return inventory


def write_task_payload(
    run_dir: Path,
    workspace: Path,
    task: TaskPaths,
    *,
    extra: dict | None = None,
) -> Path:
    payload = {
        "workspace": str(workspace.resolve()),
        "question": json.loads(
            (task.task_dir / "task.json").read_text(encoding="utf-8")
        ).get("question", ""),
        "prompt": build_external_prompt(task),
        "files": file_inventory(workspace),
        "model": MODEL_NAME,
        "base_url": GATEWAY_BASE_URL,
        **(extra or {}),
    }
    path = run_dir / "external_task.json"
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    path.chmod(0o600)
    return path


def runner_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = os.environ.copy()
    env.update(
        {
            "DF_API_KEY": GATEWAY_API_KEY,
            "DF_MODEL": MODEL_NAME,
            "DF_API_BASE": GATEWAY_BASE_URL,
            # litellm/openai clients read these; keep both spellings.
            "OPENAI_API_KEY": GATEWAY_API_KEY,
            "OPENAI_API_BASE": GATEWAY_BASE_URL,
            "OPENAI_BASE_URL": GATEWAY_BASE_URL,
        }
    )
    env.pop("ANTHROPIC_BASE_URL", None)
    env.pop("ANTHROPIC_AUTH_TOKEN", None)
    env.pop("ANTHROPIC_API_KEY", None)
    if extra:
        env.update(extra)
    return env


def parse_runner_payload(stdout: str) -> dict:
    for line in reversed(stdout.splitlines()):
        if line.startswith(RESULT_MARKER):
            try:
                return json.loads(line[len(RESULT_MARKER):].strip())
            except json.JSONDecodeError:
                continue
    return {}


def run_external(
    system: str,
    task: TaskPaths,
    work_root: Path,
    *,
    python_env_var: str,
    default_python: str,
    runner_filename: str,
    extra_payload: dict | None = None,
    env_extra: dict[str, str] | None = None,
) -> HarnessResult:
    run_dir, workspace = prepare_workspace(task, work_root)
    payload_path = write_task_payload(
        run_dir, workspace, task, extra=extra_payload
    )
    agent_dir = Path(__file__).resolve().parent / "external_agents"
    python_exe = os.environ.get(python_env_var, default_python)
    cmd = [python_exe, str(agent_dir / runner_filename), str(payload_path)]
    started = time.monotonic()
    try:
        proc = subprocess.run(
            cmd,
            cwd=workspace,
            env=runner_env(env_extra),
            capture_output=True,
            text=True,
            timeout=TASK_TIMEOUT_SEC + 300,
        )
    except subprocess.TimeoutExpired:
        return HarnessResult(
            task_id=task.task_id,
            system=system,
            ok=False,
            error=f"wall-clock timeout after {TASK_TIMEOUT_SEC}s",
            wall_time_sec=TASK_TIMEOUT_SEC,
            productive_time_sec=TASK_TIMEOUT_SEC,
        )
    elapsed = time.monotonic() - started
    (run_dir / "stdout.log").write_text(proc.stdout, encoding="utf-8", errors="replace")
    (run_dir / "stderr.log").write_text(proc.stderr, encoding="utf-8", errors="replace")

    payload = parse_runner_payload(proc.stdout)
    combined = proc.stdout + "\n" + proc.stderr
    if payload.get("infra") or (proc.returncode != 0 and looks_infra(combined)):
        raise InfraFailure(f"{system} infra failure: {combined[-800:]}")

    prediction = workspace / "prediction.csv"
    ok = prediction.is_file() and prediction.stat().st_size > 0
    if ok:
        shutil.copyfile(prediction, run_dir / "prediction.csv")
    error = str(payload.get("error") or "")
    if not ok and not error:
        error = f"no prediction.csv; rc={proc.returncode}; tail={combined[-500:]}"
    return HarnessResult(
        task_id=task.task_id,
        system=system,
        ok=ok,
        prediction_csv=str(run_dir / "prediction.csv") if ok else "",
        error="" if ok else error,
        productive_time_sec=elapsed,
        wall_time_sec=elapsed,
        usage=payload.get("usage") or {},
        details={
            "returncode": proc.returncode,
            "runner": {k: v for k, v in payload.items() if k not in ("usage",)},
            "stderr_tail": proc.stderr[-400:],
        },
    )
