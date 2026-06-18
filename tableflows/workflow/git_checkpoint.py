from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path
from typing import Any

from tableflows.contracts import RunMetadata


def _run_git(args: list[str], repo_root: Path) -> str:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            check=False,
        )
    except Exception:
        return ""
    if proc.returncode != 0:
        return ""
    return (proc.stdout or "").strip()


def stable_json_hash(value: Any) -> str:
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def collect_git_checkpoint(
    repo_root: str | Path,
    *,
    run_id: str,
    task_id: str = "",
    model: str = "",
    seed: str = "0",
    ablation_mode: str = "",
    workflow_config: dict[str, Any] | None = None,
    artifact_hashes: dict[str, str] | None = None,
) -> RunMetadata:
    root = Path(repo_root)
    config = workflow_config or {}
    status = _run_git(["status", "--porcelain"], root)
    diff = _run_git(["diff", "--binary", "--", "."], root)
    return RunMetadata(
        run_id=run_id,
        task_id=task_id,
        model=model,
        seed=str(seed),
        ablation_mode=ablation_mode,
        workflow_config=config,
        workflow_config_hash=stable_json_hash(config),
        git_commit=_run_git(["rev-parse", "HEAD"], root),
        git_branch=_run_git(["rev-parse", "--abbrev-ref", "HEAD"], root),
        git_dirty=bool(status),
        git_diff_hash=hashlib.sha256(diff.encode("utf-8", errors="ignore")).hexdigest() if diff else "",
        artifact_hashes=artifact_hashes or {},
    )
