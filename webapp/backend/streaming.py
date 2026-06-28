"""Progress streaming bridge.

The tableflow SDK already logs INFO-level start/done lines for every stage on
the parent ``tableflow`` logger. We attach a per-run logging.Handler that
appends those records to the run's event list (via ``RunState.emit``), which
SSE connections replay and follow.

Threading note: stage runners execute inside ``asyncio.to_thread`` worker
threads, so ``Handler.emit`` is called off the event loop thread. We therefore
hand records to the loop via ``call_soon_threadsafe`` before mutating shared
state touched by the event loop.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Callable

TABLEFLOW_LOGGER = "tableflow"


class RunLogHandler(logging.Handler):
    """Forward ``tableflow`` log records into a run's event list."""

    def __init__(
        self,
        emit: Callable[[dict[str, Any]], None],
        loop: asyncio.AbstractEventLoop,
    ) -> None:
        super().__init__(level=logging.INFO)
        self._emit = emit
        self._loop = loop

    def emit(self, record: logging.LogRecord) -> None:  # type: ignore[override]
        try:
            message = record.getMessage()
        except Exception:  # pragma: no cover - defensive
            return
        event = {"type": "progress", "logger": record.name, "line": message}
        # Hop back onto the event loop thread before mutating run state.
        self._loop.call_soon_threadsafe(self._emit, event)


def attach(
    emit: Callable[[dict[str, Any]], None], loop: asyncio.AbstractEventLoop
) -> RunLogHandler:
    """Attach a fresh handler to the tableflow logger and return it."""
    handler = RunLogHandler(emit, loop)
    logging.getLogger(TABLEFLOW_LOGGER).addHandler(handler)
    return handler


def detach(handler: RunLogHandler) -> None:
    """Remove a previously attached handler."""
    logging.getLogger(TABLEFLOW_LOGGER).removeHandler(handler)
