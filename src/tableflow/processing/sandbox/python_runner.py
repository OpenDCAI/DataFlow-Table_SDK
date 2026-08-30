from __future__ import annotations

import json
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
        return {**asdict(self), "ok": self.ok}


def run_solution_script(
    *,
    script_path: str | Path,
    input_dir: str | Path,
    output_dir: str | Path,
    timeout_sec: int,
    sandbox_enabled: bool = True,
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
    env = _execution_environment(
        script=script,
        input_root=input_root,
        output_root=output,
        sandbox_enabled=sandbox_enabled,
    )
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
            # If compatibility execution also fails, keep the canonical
            # directory-ABI result.  The second traceback is not the failure
            # the model must repair and previously obscured the real error.
    return PythonExecutionResult(
        returncode=completed.returncode,
        stdout=completed.stdout[-20000:],
        stderr=completed.stderr[-20000:],
        command=command,
        output_files=output_files,
    )


def _execution_environment(
    *,
    script: Path,
    input_root: Path,
    output_root: Path,
    sandbox_enabled: bool,
) -> dict[str, str]:
    """Return a deterministic, credential-free environment for generated code."""

    passthrough = {
        "COMSPEC",
        "PATH",
        "PATHEXT",
        "SYSTEMDRIVE",
        "SYSTEMROOT",
        "WINDIR",
        "LANG",
        "LC_ALL",
    }
    env = {
        key: value
        for key, value in os.environ.items()
        if key.upper() in passthrough and isinstance(value, str)
    }
    env.update(
        {
            "PYTHONHASHSEED": "0",
            "PYTHONIOENCODING": "utf-8",
            "PYTHONUTF8": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
    )
    if not sandbox_enabled:
        return env

    # Windows limits directory creation below the nominal 260-character file
    # boundary. Benchmark/service run roots can already be deep, so keep this
    # private component short instead of turning a completed generation into a
    # post-generation WinError 206.
    temporary_root = script.parent / ".t"
    temporary_root.mkdir(parents=True, exist_ok=True)
    bootstrap_root = Path(__file__).resolve().parent
    import_roots = [
        Path(item).resolve()
        for item in sys.path
        if item and Path(item).exists()
    ]
    read_roots = list(
        dict.fromkeys(
            [
                script.parent,
                input_root,
                output_root,
                temporary_root,
                bootstrap_root,
                Path(sys.executable).resolve().parent,
                *import_roots,
            ]
        )
    )
    env.update(
        {
            "DF_PROCESSING_SANDBOX_ACTIVE": "1",
            "DF_PROCESSING_SANDBOX_READ_ROOTS": json.dumps(
                [str(path) for path in read_roots], ensure_ascii=False
            ),
            "DF_PROCESSING_SANDBOX_WRITE_ROOTS": json.dumps(
                [str(output_root), str(temporary_root)], ensure_ascii=False
            ),
            "PYTHONPATH": str(bootstrap_root),
            "TEMP": str(temporary_root),
            "TMP": str(temporary_root),
        }
    )
    return env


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
