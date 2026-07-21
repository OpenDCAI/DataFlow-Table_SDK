"""Session store for the web UI (single-user, local tool).

A session owns a work directory under ``tableflow_runs/webapp/<sid>/`` with an
``uploads/`` subfolder for user files. Active runs live in process memory, but
session file workspaces are recovered from disk after a backend restart. For
multi-user deployment the metadata would move to SQLite plus per-user
isolation (see plan's "future" section).
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

WEBAPP_ROOT = Path("tableflow_runs/webapp")
MAX_HISTORY_ROUNDS = 10  # Keep last 10 rounds (20 messages: 10 user + 10 assistant)
_SESSION_ID_RE = re.compile(r"^[0-9a-f]{12}$")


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
    resume_token: str | None = None
    resume_context: dict[str, Any] = field(default_factory=dict)

    def emit(self, event: dict[str, Any]) -> None:
        """Append a progress event and wake any listeners."""
        self.events.append(event)
        if self.updated is not None:
            self.updated.set()


@dataclass
class ConversationMessage:
    """A single message in the conversation history."""
    role: str  # "user" or "assistant"
    content: str
    # For user messages: file paths that were attached
    file_paths: list[str] = field(default_factory=list)
    # For assistant messages: artifact paths that were generated
    artifact_paths: list[str] = field(default_factory=list)


@dataclass
class Session:
    session_id: str
    work_dir: Path
    runs: dict[str, RunState] = field(default_factory=dict)
    conversation_history: list[ConversationMessage] = field(default_factory=list)

    @property
    def uploads_dir(self) -> Path:
        return self.work_dir / "uploads"

    def trim_history(self) -> None:
        """Trim conversation history to last MAX_HISTORY_ROUNDS rounds."""
        max_messages = MAX_HISTORY_ROUNDS * 2
        if len(self.conversation_history) > max_messages:
            # Keep only the most recent messages
            self.conversation_history = self.conversation_history[-max_messages:]


class SessionStore:
    def __init__(self, root: Path = WEBAPP_ROOT) -> None:
        self._root = root
        self._sessions: dict[str, Session] = {}

    def create(self) -> Session:
        sid = uuid.uuid4().hex[:12]
        work_dir = self._work_dir(sid)
        (work_dir / "uploads").mkdir(parents=True, exist_ok=True)
        session = Session(session_id=sid, work_dir=work_dir)
        self._sessions[sid] = session
        return session

    def get(self, sid: str) -> Session:
        if sid not in self._sessions:
            work_dir = self._work_dir(sid)
            if not work_dir.is_dir():
                raise KeyError(sid)
            # Uvicorn reloads and backend restarts clear the in-memory index,
            # while uploaded files and artifacts remain on disk. Rehydrate the
            # lightweight session metadata so a browser's stored session ID
            # remains usable. In-flight runs intentionally cannot be restored.
            (work_dir / "uploads").mkdir(parents=True, exist_ok=True)
            self._sessions[sid] = Session(session_id=sid, work_dir=work_dir)
        return self._sessions[sid]

    def _work_dir(self, sid: str) -> Path:
        if not _SESSION_ID_RE.fullmatch(sid):
            raise KeyError(sid)
        return (self._root / sid).resolve()

    def new_run(self, session: Session, task: str) -> RunState:
        rid = uuid.uuid4().hex[:12]
        run = RunState(run_id=rid, task=task)
        session.runs[rid] = run
        return run


# Module-level singleton store.
store = SessionStore()
