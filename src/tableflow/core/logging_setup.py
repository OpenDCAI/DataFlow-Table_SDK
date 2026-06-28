"""Unified logging setup for the TableFlow SDK.

All modules use ``logging.getLogger(__name__)`` (names like ``tableflow.xxx``).
This configures the shared parent logger ``tableflow`` once, sending records to
both the console and a log file. Call :func:`setup_logging` from a public entry
point; it is idempotent and safe to call repeatedly.
"""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

_CONFIGURED = False


def setup_logging(level: str | None = None, log_file: str | None = None) -> None:
    """Configure the ``tableflow`` logger once (console + file).

    level:    log level; defaults to env ``DF_LOG_LEVEL`` or ``INFO``.
    log_file: file path; defaults to env ``DF_LOG_FILE`` or
              ``tableflow_runs/tableflow.log``.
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
        file_handler = logging.FileHandler(path, encoding="utf-8")
        file_handler.setFormatter(fmt)
        root.addHandler(file_handler)
    except Exception:
        # Console logging still works even if the file can't be opened.
        pass
