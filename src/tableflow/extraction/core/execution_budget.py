"""Explicit caller-owned budgets for native DuckDB result materialization."""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import math
import threading

import duckdb
import pandas as pd


class NativeExecutionBudgetExceeded(RuntimeError):
    pass


@dataclass(frozen=True)
class NativeExecutionBudget:
    maximum_rows: int
    maximum_bytes: int | None = None
    timeout_seconds: float | None = None

    def __post_init__(self):
        for name in ('maximum_rows', 'maximum_bytes'):
            value = getattr(self, name)
            if value is None and name == 'maximum_bytes':
                continue
            if type(value) is not int or value < 0:
                raise ValueError(name + ' must be an explicit nonnegative integer')
        if self.timeout_seconds is not None and (
                type(self.timeout_seconds) not in (int, float) or not math.isfinite(self.timeout_seconds)
                or self.timeout_seconds <= 0):
            raise ValueError('timeout_seconds must be positive')


_budget = ContextVar('native_execution_budget', default=None)


@contextmanager
def native_execution_budget(*, maximum_rows, maximum_bytes=None, timeout_seconds=None):
    """Scope a budget to synchronous native execution; no hidden default cap."""
    token = _budget.set(NativeExecutionBudget(maximum_rows, maximum_bytes, timeout_seconds))
    try:
        yield
    finally:
        _budget.reset(token)


def _exceeded(detail):
    return NativeExecutionBudgetExceeded(
        'Native SQL execution budget exceeded: ' + detail + '. No partial result was delivered. '
        'Recheck joins and the requested output grain; do not add an arbitrary LIMIT to claim success. '
        'Legitimate larger outputs require an explicitly larger budget or a streaming artifact route.')


def execute_dataframe(connection, sql):
    budget = _budget.get()
    if budget is None:
        return connection.execute(sql).df()
    expired = threading.Event()

    def interrupt():
        expired.set()
        try:
            connection.interrupt()
        except duckdb.Error:
            pass

    timer = threading.Timer(budget.timeout_seconds, interrupt) if budget.timeout_seconds is not None else None
    if timer:
        timer.daemon = True
        timer.start()
    try:
        cursor = connection.execute(sql)
        frames, count, size = [], 0, 0
        while True:
            frame = cursor.fetch_df_chunk(vectors_per_chunk=1)
            if expired.is_set():
                raise _exceeded('local SQL timeout')
            if frame.empty:
                return pd.concat(frames, ignore_index=True) if frames else frame
            count += len(frame)
            if count > budget.maximum_rows:
                raise _exceeded('more than ' + str(budget.maximum_rows) + ' result rows')
            if budget.maximum_bytes is not None:
                size += int(frame.memory_usage(index=False, deep=True).sum())
                if size > budget.maximum_bytes:
                    raise _exceeded('result DataFrame exceeds ' + str(budget.maximum_bytes) + ' bytes')
            frames.append(frame)
    except duckdb.InterruptException as exc:
        if expired.is_set():
            raise _exceeded('local SQL timeout') from exc
        raise
    finally:
        if timer:
            timer.cancel()
            timer.join()
