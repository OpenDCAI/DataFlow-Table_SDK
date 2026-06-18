from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .config import ProcessingSDKCCConfig, REPO_ROOT


@dataclass
class RunResult:
    task_id: str
    dataset: str
    model: str
    status: str
    success: bool = False
    score: float | None = None
    run_dir: str = ""
    run_summary_path: str = ""
    usage_path: str = ""
    stdout_log: str = ""
    stderr_log: str = ""
    command: list[str] = field(default_factory=list)
    elapsed_sec: float = 0.0
    error: str = ""
    dry_run: bool = False
    usage: dict[str, Any] = field(default_factory=dict)
    artifact_hashes: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class ProcessingSDKEntry:
    """Small public entrypoint for the pure Claude Agent SDK processing route."""

    def __init__(self, config: ProcessingSDKCCConfig | None = None):
        self.config = config or ProcessingSDKCCConfig.from_env()

    def build_cli_command(self, task_id: str) -> list[str]:
        cfg = self.config
        return [
            sys.executable,
            "-m",
            "tableflows.processing.cli",
            "--execution-strategy",
            "sdk_processing",
            "--model",
            cfg.model,
            "--tasks",
            task_id,
            "--input-path",
            cfg.input_path,
            "--output-path",
            cfg.output_prefix,
            "--trajectory-dir",
            cfg.trajectory_dir,
            "--score-threshold",
            str(cfg.score_threshold),
        ]

    def run_task(self, task_id: str, *, logs_dir: str | Path | None = None) -> RunResult:
        cfg = self.config
        command = self.build_cli_command(task_id)
        started = time.time()

        if cfg.dry_run:
            return RunResult(
                task_id=task_id,
                dataset=cfg.dataset,
                model=cfg.model,
                status="dry_run",
                command=command,
                elapsed_sec=0.0,
                dry_run=True,
            )

        log_root = Path(logs_dir) if logs_dir else REPO_ROOT / "artifacts" / "processing_sdk_cc" / "logs"
        log_root.mkdir(parents=True, exist_ok=True)
        safe_task = "".join(ch if ch.isalnum() or ch in {"-", "_"} else "_" for ch in task_id)
        stdout_log = log_root / f"{safe_task}_{_safe_slug(cfg.model)}.stdout.log"
        stderr_log = log_root / f"{safe_task}_{_safe_slug(cfg.model)}.stderr.log"

        env = cfg.to_runtime_env()
        with stdout_log.open("w", encoding="utf-8") as stdout, stderr_log.open(
            "w", encoding="utf-8"
        ) as stderr:
            proc = subprocess.run(
                command,
                cwd=REPO_ROOT,
                env=env,
                text=True,
                stdout=stdout,
                stderr=stderr,
                timeout=cfg.task_timeout_sec,
            )

        run_dir = latest_task_run(cfg.expected_output_root, task_id)
        if run_dir is None:
            return RunResult(
                task_id=task_id,
                dataset=cfg.dataset,
                model=cfg.model,
                status="no_run_summary",
                command=command,
                stdout_log=str(stdout_log),
                stderr_log=str(stderr_log),
                elapsed_sec=time.time() - started,
                error=f"subprocess returncode={proc.returncode}; no run_summary found",
            )

        parsed = parse_run_summary(run_dir)
        return RunResult(
            task_id=task_id,
            dataset=cfg.dataset,
            model=cfg.model,
            status="completed" if proc.returncode == 0 else "subprocess_error",
            success=bool(parsed.get("success", False)),
            score=float(parsed.get("score", 0.0) or 0.0),
            run_dir=str(run_dir),
            run_summary_path=str(run_dir / "run_summary.json"),
            usage_path=str(run_dir / "sdk_processing" / "usage.json"),
            stdout_log=str(stdout_log),
            stderr_log=str(stderr_log),
            command=command,
            elapsed_sec=time.time() - started,
            error="" if proc.returncode == 0 else f"subprocess returncode={proc.returncode}",
            usage=dict(parsed.get("usage", {})),
            artifact_hashes=hash_run_artifacts(run_dir),
        )


def latest_task_run(output_root: Path, task_id: str) -> Path | None:
    if not output_root.is_dir():
        return None
    candidates = [
        path
        for path in output_root.glob(f"{task_id}_20*")
        if path.is_dir() and (path / "run_summary.json").is_file()
    ]
    if not candidates:
        return None
    return max(candidates, key=lambda path: path.stat().st_mtime)


def parse_run_summary(run_dir: Path) -> dict[str, Any]:
    summary_path = run_dir / "run_summary.json"
    data = json.loads(summary_path.read_text(encoding="utf-8"))
    usage_path = run_dir / "sdk_processing" / "usage.json"
    usage = json.loads(usage_path.read_text(encoding="utf-8")) if usage_path.is_file() else {}
    data["usage"] = usage
    return data


def hash_run_artifacts(run_dir: Path) -> dict[str, str]:
    hashes: dict[str, str] = {}
    for path in sorted(run_dir.rglob("*")):
        if not path.is_file():
            continue
        if path.suffix.lower() not in {".csv", ".xlsx", ".xlsm", ".json", ".py"}:
            continue
        try:
            hashes[str(path.relative_to(run_dir))] = _sha256_file(path)
        except OSError:
            continue
    return hashes


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _safe_slug(value: str) -> str:
    return "".join(ch if ch.isalnum() or ch in {"-", "_"} else "_" for ch in value)
