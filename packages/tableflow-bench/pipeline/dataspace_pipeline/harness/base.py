"""Harness base: shared result shape, timing rules, and infra-retry policy.

Timing rule (per user requirement): recorded task time EXCLUDES time spent in
API-level retries (overload/5xx/network). Each harness therefore splits its
wall time into productive time and retry time, and reports both.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Callable


@dataclass
class HarnessResult:
    task_id: str
    system: str
    ok: bool                       # produced a valid prediction.csv
    prediction_csv: str = ""
    error: str = ""
    # Timing (seconds).
    productive_time_sec: float = 0.0   # excludes API retry waits
    retry_time_sec: float = 0.0        # accumulated API-retry wait
    wall_time_sec: float = 0.0
    # Token usage (Claude-style keys preferred; openai accepted).
    usage: dict = field(default_factory=dict)
    # Number of infra retries consumed.
    infra_retries: int = 0
    # Raw audit payload (stdout excerpt, run metadata, etc).
    details: dict = field(default_factory=dict)

    @property
    def total_cost_usd(self) -> float:
        from ..metrics import usage_cost_usd

        # CLI-reported cost (Claude Code's own accounting) is authoritative:
        # streaming message usage carries session-cumulative fields, so naive
        # per-message accumulation over-counts. Trust the provider's number
        # when present.
        reported = self.usage.get("total_cost_usd")
        if isinstance(reported, (int, float)) and reported > 0:
            return float(reported)
        return usage_cost_usd(self.usage)


class InfraFailure(Exception):
    """An infrastructure failure that must never finalize a task.

    Raised on API overload/5xx/timeouts/network errors. The runner retries the
    whole task (fresh session) up to MAX_INFRA_RETRIES, accumulating retry time.
    """


class TaskTimeout(Exception):
    """The agent exceeded the wall-clock budget: a finalized (wrong) outcome."""


def now() -> float:
    return time.monotonic()


class RetryClock:
    """Accumulates API-retry wait time separately from productive time."""

    def __init__(self) -> None:
        self.retry_sec = 0.0
        self._started = time.monotonic()

    def productive(self) -> float:
        return time.monotonic() - self._started - self.retry_sec

    def record_retry(self, seconds: float) -> None:
        self.retry_sec += max(0.0, seconds)

    def wall(self) -> float:
        return time.monotonic() - self._started


HarnessCallable = Callable[[], HarnessResult]
