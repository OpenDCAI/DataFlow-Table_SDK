"""Shared naming convention for generated artifacts and run directories.

Every route generates its own transient files (charts, extraction adapters,
processing/webapp run folders). Naming them consistently — sortable by time,
readable by content, and collision-safe — makes a directory listing usable
without opening each file, and keeps concurrent runs from overwriting each
other. The convention:

    <UTC timestamp>_<kind>_<short id>[.<ext>]

- The timestamp sorts lexicographically the same as chronologically and
  tells a human when the artifact was produced without stat-ing the file.
- ``kind`` is a short, human-readable token describing the artifact's
  content (e.g. ``bar``, ``dedup``, ``adapter``), not an implementation
  detail like a class name.
- The short id is a low-collision suffix so two artifacts produced in the
  same second never overwrite each other.

This mirrors the pattern used by most logging/build/CI tooling (e.g.
`20260807T071406Z_bar_a1b2c3d4.png`) rather than a bare UUID, which sorts
randomly and carries no information about *when* or *what*.
"""

from __future__ import annotations

import re
import uuid
from datetime import datetime, timezone

_SLUG_RE = re.compile(r"[^a-z0-9]+")


def _slugify(kind: str) -> str:
    slug = _SLUG_RE.sub("-", kind.strip().lower()).strip("-")
    return slug or "artifact"


def timestamp_prefix(now: datetime | None = None) -> str:
    """Return a sortable, filename-safe UTC timestamp, e.g. ``20260807T071406Z``."""
    moment = now or datetime.now(timezone.utc)
    return moment.strftime("%Y%m%dT%H%M%SZ")


def short_id(length: int = 8) -> str:
    """Return a low-collision random suffix (lowercase hex)."""
    return uuid.uuid4().hex[:length]


def new_artifact_name(kind: str, *, ext: str = "", now: datetime | None = None) -> str:
    """Build a `<timestamp>_<kind>_<short id>[.<ext>]` artifact filename.

    ``kind`` should describe content (``bar``, ``dedup``, ``adapter``), not an
    implementation detail. ``ext`` is added without a leading dot if given.
    """
    stem = f"{timestamp_prefix(now)}_{_slugify(kind)}_{short_id()}"
    return f"{stem}.{ext.lstrip('.')}" if ext else stem


def new_run_dir_name(kind: str, *, now: datetime | None = None) -> str:
    """Build a `<timestamp>_<kind>_<short id>` run/session directory name."""
    return new_artifact_name(kind, now=now)
