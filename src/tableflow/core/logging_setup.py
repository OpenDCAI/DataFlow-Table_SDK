"""Unified logging setup for the TableFlow SDK.

All modules use ``logging.getLogger(__name__)`` (names like ``tableflow.xxx``).
This configures the shared parent logger ``tableflow`` once, sending records to
both the console and a log file. Call :func:`setup_logging` from a public entry
point; it is idempotent and safe to call repeatedly.

Division of responsibility (do not mix concerns):

- This file stream is the **ops-diagnosis channel**: startup failures, proxy
  problems, environment issues, anything an operator greps when a run misbehaves.
  It rotates daily and keeps a bounded window, so it may be treated as
  disposable.
- Per-run structured artifacts (``request_events.json``, ``transcript.json``,
  ``run_manifest.json``, records under each stage's run directory) are the
  **audit source of truth** for token accounting, latency, and outcome analysis.
  Never mine this log stream for such data; read those artifacts instead.
"""

from __future__ import annotations

import logging
import os
import sys
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path

_CONFIGURED = False

# Keep one month of daily files; the active file is always ``tableflow.log``.
LOG_ROTATE_WHEN = "midnight"
LOG_BACKUP_COUNT = 30


def setup_logging(level: str | None = None, log_file: str | None = None) -> None:
    """Configure the ``tableflow`` logger once (console + rotating file).

    level:    log level; defaults to env ``DF_LOG_LEVEL`` or ``INFO``.
    log_file: file path; defaults to env ``DF_LOG_FILE`` or
              ``tableflow_runs/tableflow.log``. Rotates daily at local
              midnight; backups named ``tableflow.log.YYYY-MM-DD`` are kept
              for :data:`LOG_BACKUP_COUNT` days.
    Idempotent: only the first call installs handlers.
    """
    global _CONFIGURED
    if _CONFIGURED:
        return
    _CONFIGURED = True

    lvl = (level or os.getenv("DF_LOG_LEVEL", "INFO")).upper()
    root = logging.getLogger("tableflow")
    root.setLevel(lvl)
    root.propagate = False

    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s", "%H:%M:%S")

    stream = logging.StreamHandler(sys.stderr)
    stream.setFormatter(fmt)
    root.addHandler(stream)

    path = Path(log_file or os.getenv("DF_LOG_FILE", "tableflow_runs/tableflow.log"))
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        file_handler = TimedRotatingFileHandler(
            path,
            when=LOG_ROTATE_WHEN,
            backupCount=LOG_BACKUP_COUNT,
            encoding="utf-8",
            delay=True,
        )
        file_handler.setFormatter(fmt)
        root.addHandler(file_handler)
    except Exception:
        # Console logging still works even if the file can't be opened.
        pass
