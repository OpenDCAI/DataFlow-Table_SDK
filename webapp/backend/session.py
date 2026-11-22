"""Session store for the web UI (single-user, local tool).

A session owns a work directory under ``tableflow_runs/webapp/<sid>/`` with an
``uploads/`` subfolder for user files. Active runs live in process memory, but
session metadata and chat transcripts are persisted to
``<work_dir>/session.json`` so multiple past sessions survive a backend
restart and can be listed, reopened, or deleted from the UI. For multi-user
deployment the metadata would move to SQLite plus per-user isolation.
"""

from __future__ import annotations

import json
import logging
import re
import shutil
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger("tableflow.webapp")

WEBAPP_ROOT = Path("tableflow_runs/webapp")
MAX_HISTORY_ROUNDS = 10  # Keep last 10 rounds (20 messages: 10 user + 10 assistant)
SESSION_META_FILE = "session.json"
_SESSION_ID_RE = re.compile(r"^[0-9a-f]{12}$")
# A session title is derived from its first user message; keep it short enough
# to fit the sidebar without wrapping.
_TITLE_MAX_CHARS = 40


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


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
    created_at: str = field(default_factory=_now_iso)
    updated_at: str = field(default_factory=_now_iso)
    title: str = ""
    # Full chat transcript as the frontend renders it. The backend does not
    # interpret these beyond persisting them, so the UI can restore a past
    # session verbatim (messages, traces, artifacts) after a restart.
    messages: list[dict[str, Any]] = field(default_factory=list)

    @property
    def uploads_dir(self) -> Path:
        return self.work_dir / "uploads"

    @property
    def meta_path(self) -> Path:
        return self.work_dir / SESSION_META_FILE

    def trim_history(self) -> None:
        """Trim conversation history to last MAX_HISTORY_ROUNDS rounds."""
        max_messages = MAX_HISTORY_ROUNDS * 2
        if len(self.conversation_history) > max_messages:
            # Keep only the most recent messages
            self.conversation_history = self.conversation_history[-max_messages:]

    def derive_title(self) -> str:
        """Title shown in the session list: the first user message, truncated.

        Returns "" when the session has no user message yet. The placeholder
        wording is deliberately NOT baked in here: the web UI is bilingual and
        renders its own localized "New session" label for an empty title.
        """
        if self.title:
            return self.title
        for message in self.messages:
            if message.get("role") != "user":
                continue
            text = str(message.get("text") or "").strip().replace("\n", " ")
            if not text:
                continue
            if len(text) > _TITLE_MAX_CHARS:
                return text[:_TITLE_MAX_CHARS].rstrip() + "…"
            return text
        return ""

    def to_meta(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "title": self.title,
            "messages": self.messages,
            "conversation_history": [asdict(m) for m in self.conversation_history],
        }

    def save(self) -> None:
        """Persist metadata + transcript. Best-effort: never break a request."""
        try:
            self.work_dir.mkdir(parents=True, exist_ok=True)
            payload = json.dumps(self.to_meta(), ensure_ascii=False, indent=2)
            # Write via a temp file so a crash mid-write can't truncate the
            # existing transcript.
            tmp = self.meta_path.with_suffix(".json.tmp")
            tmp.write_text(payload, encoding="utf-8")
            tmp.replace(self.meta_path)
        except Exception as exc:  # pragma: no cover - persistence is best-effort
            logger.warning("failed to persist session %s: %s", self.session_id, exc)

    def touch(self) -> None:
        self.updated_at = _now_iso()


def _session_from_meta(sid: str, work_dir: Path) -> Session:
    """Rebuild a Session from its on-disk metadata, tolerating a missing file."""
    session = Session(session_id=sid, work_dir=work_dir)
    meta_path = work_dir / SESSION_META_FILE
    if not meta_path.is_file():
        return session
    try:
        raw = json.loads(meta_path.read_text(encoding="utf-8"))
    except Exception as exc:  # pragma: no cover - corrupt metadata
        logger.warning("unreadable session metadata for %s: %s", sid, exc)
        return session
    session.created_at = str(raw.get("created_at") or session.created_at)
    session.updated_at = str(raw.get("updated_at") or session.updated_at)
    session.title = str(raw.get("title") or "")
    messages = raw.get("messages")
    if isinstance(messages, list):
        session.messages = [m for m in messages if isinstance(m, dict)]
    history = raw.get("conversation_history")
    if isinstance(history, list):
        session.conversation_history = [
            ConversationMessage(
                role=str(item.get("role") or ""),
                content=str(item.get("content") or ""),
                file_paths=list(item.get("file_paths") or []),
                artifact_paths=list(item.get("artifact_paths") or []),
            )
            for item in history
            if isinstance(item, dict)
        ]
    return session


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
        session.save()
        return session

    def get(self, sid: str) -> Session:
        if sid not in self._sessions:
            work_dir = self._work_dir(sid)
            if not work_dir.is_dir():
                raise KeyError(sid)
            # Uvicorn reloads and backend restarts clear the in-memory index,
            # while uploaded files, artifacts, and session.json remain on disk.
            # Rehydrate metadata and the transcript so a stored session ID stays
            # usable. In-flight runs intentionally cannot be restored.
            (work_dir / "uploads").mkdir(parents=True, exist_ok=True)
            self._sessions[sid] = _session_from_meta(sid, work_dir)
        return self._sessions[sid]

    def list(self) -> list[Session]:
        """All known sessions, newest activity first.

        Reads from disk so sessions created before a restart (or by another
        browser tab) are included, not just the ones in this process's cache.
        """
        if self._root.is_dir():
            for child in self._root.iterdir():
                if not child.is_dir() or not _SESSION_ID_RE.fullmatch(child.name):
                    continue
                if child.name not in self._sessions:
                    self._sessions[child.name] = _session_from_meta(child.name, child.resolve())
        return sorted(
            self._sessions.values(), key=lambda s: s.updated_at, reverse=True
        )

    def delete(self, sid: str) -> None:
        """Remove a session's work directory and drop it from the index."""
        work_dir = self._work_dir(sid)
        self._sessions.pop(sid, None)
        if work_dir.is_dir():
            shutil.rmtree(work_dir, ignore_errors=True)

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
