"""File-contract script execution: ``--input`` / ``--output_path_dir``."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Callable, Sequence

from .bounded import run_bounded_process
from .contracts import ProcessExecutionResult


def file_io_command(
    script_path: Path,
    input_paths: Sequence[Path],
    output_dir: Path,
    *,
    interpreter: str | None = None,
) -> list[str]:
    """Assemble the documented file-ABI argv for a generated script.

    ``input_paths`` holds one directory for the canonical contract, or the
    explicit file list of the legacy multi-file compatibility ABI.
    """

    return [
        interpreter or sys.executable,
        str(script_path),
        "--input",
        *(str(path) for path in input_paths),
        "--output_path_dir",
        str(output_dir),
    ]


def collect_output_files(output_dir: Path) -> list[str]:
    """List the files a script left under the output contract directory."""

    return [str(path) for path in output_dir.rglob("*") if path.is_file()]


def run_file_io_script(
    script_path: Path,
    *,
    input_paths: Sequence[Path],
    output_dir: Path,
    timeout_sec: float,
    env: dict[str, str] | None = None,
    cwd: Path | None = None,
    capture_dir: Path | None = None,
    total_timeout_sec: float | None = None,
    wait_sampler: Callable[[], tuple[bool, bool]] | None = None,
    interpreter: str | None = None,
) -> ProcessExecutionResult:
    """Execute one script under the file ABI on the bounded engine.

    Creates the output directory, assembles the ``--input``/``--output_path_dir``
    argv, runs the process with :func:`run_bounded_process` semantics, and
    collects the files the script left behind.  Callers own the environment
    policy (sandbox roots, bootstrap PYTHONPATH, event hooks) and the
    post-processing of the returned evidence.
    """

    output = Path(output_dir)
    output.mkdir(parents=True, exist_ok=True)
    command = file_io_command(Path(script_path), input_paths, output, interpreter=interpreter)
    result = run_bounded_process(
        command,
        timeout_sec=timeout_sec,
        total_timeout_sec=total_timeout_sec,
        env=env,
        cwd=cwd,
        capture_dir=capture_dir,
        wait_sampler=wait_sampler,
    )
    result.output_files = collect_output_files(output)
    return result
