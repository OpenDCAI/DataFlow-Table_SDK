"""Bounded child-process engine shared by analysis and processing sandboxes.

One module owns the process lifecycle for both execution stacks:

* :func:`run_bounded` keeps the analysis executors' contract — pipes are
  read incrementally with a cumulative output budget, deadline/output
  breaches raise :class:`ExecutionLimit`, and the process group is always
  force-killed on the way out.
* :func:`run_bounded_process` keeps the processing runner's contract —
  activity and total wall-clock limits (a controlled wait does not consume
  the activity budget), a deadline kill yields return code 124, a spawn
  failure yields 127, output decodes as UTF-8 with replacement, and streams
  can additionally be captured to durable files with bounded tails.

Both entry points share the same spawn flags (own process group) and the
same escalation helpers, so no caller re-implements process teardown.
"""

from __future__ import annotations

import os
import selectors
import signal
import subprocess
import time
from pathlib import Path
from typing import Callable, Sequence

from .contracts import ExecutionLimit, ProcessExecutionResult


def _process_group_kwargs() -> dict[str, object]:
    """Platform flags that give the child its own killable process group."""
    if os.name == "nt":
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


def kill_process_group(process: subprocess.Popen) -> None:
    """Force-kill the process group; idempotent and safe on a dead leader.

    Orphaned children stay in the group after the direct child exits, so the
    kill is attempted unconditionally rather than only while the leader is
    alive.
    """

    try:
        os.killpg(os.getpgid(process.pid), signal.SIGKILL)
    except (OSError, ProcessLookupError):
        pass


def terminate_process_tree(process: subprocess.Popen, *, grace_period: float = 5.0) -> None:
    """Stop the process group created for one bounded invocation.

    Escalates from a group-wide SIGTERM (or Windows ``taskkill``) to a hard
    kill so a deadline breach can never leave the spawned tree running.
    """

    if process.poll() is not None:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass
    else:
        try:
            os.killpg(os.getpgid(process.pid), signal.SIGTERM)
        except (OSError, ProcessLookupError):
            pass
    try:
        process.wait(timeout=grace_period)
    except subprocess.TimeoutExpired:
        try:
            process.kill()
        except OSError:
            pass
        try:
            process.wait(timeout=grace_period)
        except subprocess.TimeoutExpired:
            pass


def run_bounded(
    argv: list[str],
    *,
    timeout: float,
    output_limit: int = 65536,
    env: dict[str, str],
    cwd: Path | None = None,
) -> tuple[int, bytes, bytes]:
    """Read pipes incrementally so a noisy process cannot exhaust host memory.

    Raises :class:`ExecutionLimit` when the deadline or the cumulative
    output budget is exceeded; the process group is force-killed in either
    case.  Returns raw stdout/stderr bytes undecoded.
    """

    process = subprocess.Popen(
        argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        cwd=cwd,
        **_process_group_kwargs(),
    )
    buffers = [bytearray(), bytearray()]
    deadline = time.monotonic() + timeout
    try:
        with selectors.DefaultSelector() as selector:
            for index, stream in enumerate((process.stdout, process.stderr)):
                selector.register(stream, selectors.EVENT_READ, index)
            while selector.get_map():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ExecutionLimit("execution deadline exceeded")
                for key, _ in selector.select(min(remaining, 0.1)):
                    chunk = os.read(key.fileobj.fileno(), 8192)
                    if not chunk:
                        selector.unregister(key.fileobj)
                        continue
                    buffers[key.data].extend(chunk)
                    if sum(map(len, buffers)) > output_limit:
                        raise ExecutionLimit("execution output limit exceeded")
            process.wait(timeout=max(0.01, deadline - time.monotonic()))
        return process.returncode, bytes(buffers[0]), bytes(buffers[1])
    finally:
        kill_process_group(process)
        process.wait()
        process.stdout.close()
        process.stderr.close()


def _read_capture_tail(path: Path, max_bytes: int = 20_000) -> tuple[str, int, bool]:
    """Read a bounded UTF-8 tail from a durable process stream."""

    try:
        size = int(path.stat().st_size)
        with path.open("rb") as stream:
            if size > max_bytes:
                stream.seek(-max_bytes, os.SEEK_END)
            raw = stream.read(max_bytes)
        return raw.decode("utf-8", errors="replace"), size, size > max_bytes
    except OSError as exc:
        return f"Unable to read captured process output: {type(exc).__name__}: {exc}", 0, False


def _timeout_message(timeout_kind: str) -> str:
    scope = "activity" if timeout_kind == "activity" else "total wall-clock"
    return f"Child process reached its {scope} limit."


def run_bounded_process(
    command: Sequence[str],
    *,
    timeout_sec: float,
    total_timeout_sec: float | None = None,
    env: dict[str, str] | None = None,
    cwd: Path | None = None,
    capture_dir: Path | None = None,
    wait_sampler: Callable[[], tuple[bool, bool]] | None = None,
    poll_interval: float = 0.2,
    output_tail_bytes: int = 20_000,
) -> ProcessExecutionResult:
    """Run one child process under activity and total wall-clock limits.

    ``timeout_sec`` bounds *activity* — elapsed time not spent in a
    controlled wait observed through ``wait_sampler`` (which returns
    ``(sample_known, controlled_wait_active)``; a missing sample makes the
    split incomplete rather than charging the interval to user code).
    ``total_timeout_sec`` bounds total wall-clock time regardless of waits.
    A deadline kill yields ``returncode`` 124 with ``timed_out=True`` and a
    note appended to ``stderr``; a spawn failure (``OSError``) yields 127.

    When ``capture_dir`` is given, the full streams are persisted to
    ``stdout.log``/``stderr.log`` (a deadline note is appended there too)
    and the returned stdout/stderr become the bounded tails of those files;
    otherwise pipes are read through ``communicate`` and decoded as UTF-8
    with replacement.  ``evidence`` carries the bounded private facts
    (process/termination state, activity split, capture state) the caller
    may fold into its own audit records.
    """

    started = time.monotonic()
    argv = [str(part) for part in command]
    capture_root: Path | None = None
    stdout_handle = stderr_handle = None
    capture_error: str | None = None
    if capture_dir is not None:
        try:
            capture_root = Path(capture_dir).resolve()
            capture_root.mkdir(parents=True, exist_ok=True)
            stdout_handle = (capture_root / "stdout.log").open("wb")
            stderr_handle = (capture_root / "stderr.log").open("wb")
        except OSError as exc:
            capture_error = f"{type(exc).__name__}: {exc}"
            for handle in (stdout_handle, stderr_handle):
                if handle is not None:
                    try:
                        handle.close()
                    except OSError:
                        pass
            capture_root = None
            stdout_handle = stderr_handle = None
    process_kwargs: dict[str, object] = {
        "cwd": str(cwd) if cwd is not None else None,
        "env": env,
        "stdin": subprocess.DEVNULL,
        "stdout": stdout_handle if stdout_handle is not None else subprocess.PIPE,
        "stderr": stderr_handle if stderr_handle is not None else subprocess.PIPE,
        "text": stdout_handle is None,
    }
    if stdout_handle is None:
        process_kwargs.update({"encoding": "utf-8", "errors": "replace"})
    process_kwargs.update(_process_group_kwargs())

    process = None
    timeout_kind: str | None = None
    activity_elapsed = 0.0
    controlled_wait_elapsed = 0.0
    timing_complete = True
    returncode = 0
    stdout = stderr = ""
    try:
        process = subprocess.Popen(argv, **process_kwargs)
        activity_limit = max(1.0, float(timeout_sec))
        total_limit = (
            max(activity_limit, float(total_timeout_sec))
            if total_timeout_sec is not None
            else None
        )
        last_sample = time.monotonic()
        while True:
            try:
                stdout, stderr = process.communicate(timeout=poll_interval)
                break
            except subprocess.TimeoutExpired:
                now = time.monotonic()
                interval = max(0.0, now - last_sample)
                last_sample = now
                if wait_sampler is None:
                    sample_known, wait_active = True, False
                else:
                    sample_known, wait_active = wait_sampler()
                if not sample_known:
                    timing_complete = False
                if wait_active:
                    controlled_wait_elapsed += interval
                else:
                    activity_elapsed += interval
                if timing_complete and activity_elapsed >= activity_limit:
                    timeout_kind = "activity"
                    break
                if total_limit is not None and now - started >= total_limit:
                    timeout_kind = "total"
                    break
        if timeout_kind is not None:
            terminate_process_tree(process)
            try:
                stdout, stderr = process.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                stdout, stderr = process.communicate()
            message = _timeout_message(timeout_kind)
            stderr = f"{stderr or ''}\n{message}".strip()
            returncode = 124
        else:
            returncode = process.returncode
            if stdout_handle is not None:
                stdout = stderr = ""
    except OSError as exc:
        # Keep the historical return code while adding a machine-readable
        # startup fact.  No command, path, or environment is echoed here.
        returncode = 127
        stdout = ""
        stderr = f"Failed to start child process: {type(exc).__name__}: {exc}"

    # Close capture streams and expose bounded tails plus durable facts.
    for handle in (stdout_handle, stderr_handle):
        if handle is not None:
            try:
                handle.flush()
                handle.close()
            except OSError:
                pass
    stdout_handle = stderr_handle = None
    evidence: dict[str, object] = {
        "process_started": process is not None,
        "process_terminated": bool(process is not None and process.poll() is not None),
        "pid": getattr(process, "pid", None),
        "started_monotonic": round(started, 6),
        "ended_monotonic": round(time.monotonic(), 6),
        "elapsed_seconds": time.monotonic() - started,
        "timeout_kind": timeout_kind,
        "activity_elapsed_seconds": round(activity_elapsed, 3),
        "controlled_wait_seconds": round(controlled_wait_elapsed, 3),
        "timing_complete": timing_complete,
        "returncode": returncode,
        "capture_complete": capture_root is not None and capture_error is None,
        "truncated": False,
    }
    if capture_root is not None:
        stdout_path = capture_root / "stdout.log"
        stderr_path = capture_root / "stderr.log"
        if timeout_kind is not None:
            try:
                with stderr_path.open("ab") as stream:
                    stream.write(("\n" + _timeout_message(timeout_kind) + "\n").encode("utf-8"))
            except OSError as exc:
                evidence["capture_complete"] = False
                evidence["capture_error"] = f"{type(exc).__name__}: {exc}"
        stdout_text, stdout_bytes, stdout_truncated = _read_capture_tail(stdout_path, output_tail_bytes)
        stderr_text, stderr_bytes, stderr_truncated = _read_capture_tail(stderr_path, output_tail_bytes)
        if (
            not stdout_path.exists()
            or not stderr_path.exists()
            or stdout_text.startswith("Unable to read captured process output:")
            or stderr_text.startswith("Unable to read captured process output:")
        ):
            evidence["capture_complete"] = False
            evidence.setdefault("capture_error", "captured process stream is missing or unreadable")
        stdout, stderr = stdout_text, stderr_text
        evidence.update({
            "stdout_file": str(stdout_path),
            "stderr_file": str(stderr_path),
            "stdout_bytes": stdout_bytes,
            "stderr_bytes": stderr_bytes,
            "truncated": stdout_truncated or stderr_truncated,
        })
    elif capture_error:
        evidence["capture_error"] = capture_error
    return ProcessExecutionResult(
        returncode=returncode,
        stdout=stdout or "",
        stderr=stderr or "",
        command=argv,
        output_files=[],
        timed_out=timeout_kind is not None,
        evidence=evidence,
    )
