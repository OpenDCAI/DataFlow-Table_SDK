"""In-memory session store for the web UI (single-user, local tool).

A session owns a work directory under ``tableflow_runs/webapp/<sid>/`` with an
``uploads/`` subfolder for user files. Sessions live in process memory only;
they are lost on restart. For multi-user deployment this would move to SQLite
plus per-user isolation (see plan's "future" section).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

WEBAPP_ROOT = Path("tableflow_runs/webapp")


@dataclass
class RunState:
    """One chat run: a router invocation plus its accumulated progress/result.

    Progress events are appended to ``events`` (never popped), so any number of
    SSE connections — including ones that reconnect after a page refresh — can
    replay from their own cursor and then follow along live. ``version`` is
    bumped on every append so waiters can be woken via ``updated``.
    """

    run_id: str
    task: str
    events: list[dict[str, Any]] = field(default_factory=list)
    result: dict[str, Any] | None = None
    error: str | None = None
    done: bool = False
    cancelled: bool = False
    updated: Any = None  # asyncio.Event, created when the run starts
    handle: Any = None  # asyncio.Task driving the run, for cancellation
    # rel_paths of artifacts that already existed when this run started, so the
    # run's result card can show only the products THIS run produced (not the
    # leftovers from earlier runs in the same session work dir).
    artifacts_baseline: set[str] = field(default_factory=set)

    def emit(self, event: dict[str, Any]) -> None:
        """Append a progress event and wake any listeners."""
        self.events.append(event)
        if self.updated is not None:
            self.updated.set()


@dataclass
class Session:
    session_id: str
    work_dir: Path
    runs: dict[str, RunState] = field(default_factory=dict)

    @property
    def uploads_dir(self) -> Path:
        return self.work_dir / "uploads"


class SessionStore:
    def __init__(self, root: Path = WEBAPP_ROOT) -> None:
        self._root = root
        self._sessions: dict[str, Session] = {}

    def create(self) -> Session:
        sid = uuid.uuid4().hex[:12]
        work_dir = (self._root / sid).resolve()
        (work_dir / "uploads").mkdir(parents=True, exist_ok=True)
        session = Session(session_id=sid, work_dir=work_dir)
        self._sessions[sid] = session
        return session

    def get(self, sid: str) -> Session:
        if sid not in self._sessions:
            raise KeyError(sid)
        return self._sessions[sid]

    def new_run(self, session: Session, task: str) -> RunState:
        rid = uuid.uuid4().hex[:12]
        run = RunState(run_id=rid, task=task)
        session.runs[rid] = run
        return run


# Module-level singleton store.
store = SessionStore()
