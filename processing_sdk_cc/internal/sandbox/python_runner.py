from __future__ import annotations

import os
import subprocess
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Sequence


@dataclass
class PythonExecutionResult:
    returncode: int
    stdout: str
    stderr: str
    command: list[str]
    output_files: list[str]

    @property
    def ok(self) -> bool:
        return self.returncode == 0

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


def run_solution_script(
    *,
    script_path: str | Path,
    input_dir: str | Path,
    output_dir: str | Path,
    timeout_sec: int,
) -> PythonExecutionResult:
    script = Path(script_path).resolve()
    input_root = Path(input_dir).resolve()
    output = Path(output_dir).resolve()
    output.mkdir(parents=True, exist_ok=True)
    command = [
        sys.executable,
        str(script),
        "--input",
        str(input_root),
        "--output_path_dir",
        str(output),
    ]
    env = dict(os.environ)
    env["PYTHONHASHSEED"] = "0"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    completed = _run_command(
        command,
        cwd=script.parent,
        env=env,
        timeout_sec=timeout_sec,
    )
    output_files = [str(path) for path in output.rglob("*") if path.is_file()]
    if completed.returncode not in {0, 124} and not output_files:
        file_inputs = sorted(path for path in input_root.iterdir() if path.is_file())
        if file_inputs:
            legacy_command = [
                sys.executable,
                str(script),
                "--input",
                *[str(path) for path in file_inputs],
                "--output_path_dir",
                str(output),
            ]
            legacy_completed = _run_command(
                legacy_command,
                cwd=script.parent,
                env=env,
                timeout_sec=timeout_sec,
            )
            legacy_output_files = [str(path) for path in output.rglob("*") if path.is_file()]
            if legacy_completed.returncode == 0 or legacy_output_files:
                completed = legacy_completed
                command = legacy_command
                output_files = legacy_output_files
            else:
                completed.stderr = (
                    completed.stderr[-10000:]
                    + "\n\n[legacy multi-file --input retry stderr]\n"
                    + legacy_completed.stderr[-10000:]
                )
                completed.stdout = (
                    completed.stdout[-10000:]
                    + "\n\n[legacy multi-file --input retry stdout]\n"
                    + legacy_completed.stdout[-10000:]
                )
    return PythonExecutionResult(
        returncode=completed.returncode,
        stdout=completed.stdout[-20000:],
        stderr=completed.stderr[-20000:],
        command=command,
        output_files=output_files,
    )


def _run_command(
    command: Sequence[str],
    *,
    cwd: Path,
    env: dict[str, str],
    timeout_sec: int,
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            list(command),
            cwd=str(cwd),
            env=env,
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            timeout=timeout_sec,
        )
    except subprocess.TimeoutExpired as exc:
        stdout = exc.stdout or ""
        stderr = exc.stderr or ""
        if isinstance(stdout, bytes):
            stdout = stdout.decode("utf-8", errors="replace")
        if isinstance(stderr, bytes):
            stderr = stderr.decode("utf-8", errors="replace")
        timeout_message = f"Solution subprocess timed out after {timeout_sec} seconds."
        stderr = f"{stderr}\n{timeout_message}".strip()
        return subprocess.CompletedProcess(
            args=list(command),
            returncode=124,
            stdout=stdout,
            stderr=stderr,
        )
    except OSError as exc:
        return subprocess.CompletedProcess(
            args=list(command),
            returncode=127,
            stdout="",
            stderr=f"Failed to start solution subprocess: {type(exc).__name__}: {exc}",
        )
