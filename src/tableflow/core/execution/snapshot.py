"""Snapshot worker staging and outcome handling for analysis executors."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Sequence

from .bounded import run_bounded
from .contracts import invalid_snapshot_outcome, parse_snapshot_outcome


def write_snapshot_request(
    request: dict,
    staging_root: Path,
    artifact_root: Path | None = None,
) -> None:
    """Write ``request.json`` into staging and mirror it into the audit artifact."""

    encoded = json.dumps(request, ensure_ascii=False)
    (Path(staging_root) / "request.json").write_text(encoded, encoding="utf-8")
    if artifact_root is not None:
        (Path(artifact_root) / "request.json").write_text(encoded, encoding="utf-8")


def run_snapshot_worker(
    argv: Sequence[str],
    *,
    timeout: float,
    env: dict[str, str],
    cwd: Path | None = None,
) -> tuple[bytes, bytes, dict]:
    """Run one snapshot worker on the bounded engine and parse its outcome.

    Returns ``(stdout, stderr, outcome)`` where ``outcome`` always follows
    the worker contract: a non-zero exit degrades to a ``process_exit``
    failure and unparsable or invalid output degrades to ``invalid_output``.
    :class:`ExecutionLimit` still propagates so the caller keeps control of
    deadline reporting.
    """

    rc, stdout, stderr = run_bounded(list(argv), timeout=timeout, env=env, cwd=cwd)
    if rc:
        return stdout, stderr, {
            "ok": False,
            "result": None,
            "error": {
                "type": "process_exit",
                "message": f"exit={rc}; {stderr.decode(errors='replace')[-1000:]}",
            },
        }
    try:
        outcome = parse_snapshot_outcome(stdout)
    except (ValueError, UnicodeError) as exc:
        outcome = invalid_snapshot_outcome(exc)
    return stdout, stderr, outcome
