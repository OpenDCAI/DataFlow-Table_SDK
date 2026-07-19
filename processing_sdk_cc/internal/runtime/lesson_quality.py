"""
Lesson quality scoring and tracking for DataFlow-Table SDK.

Tracks per-lesson success/failure rates across runs and provides quality-weighted
ranking to prevent harmful lessons from dominating retrieval.

Inspired by MOBIMEM's quality-weighted experience memory (77.3% reuse rate) and
Mem0's conflict-aware retrieval.
"""

from __future__ import annotations

import json
import time
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


SCHEMA_VERSION = "dataflow.lesson_quality_log.v1"

# Minimum applications before quality score is considered reliable
_MIN_APPLICATIONS = 5

# Quality below this threshold triggers auto-flagging
_AUTO_FLAG_THRESHOLD = 0.2

# Recency decay factor (0-1): how quickly old results lose weight
_RECENCY_DECAY = 0.95


@dataclass
class LessonQualityEntry:
    """One application event for a lesson."""

    lesson_id: str
    task_id: str = ""
    phase: str = ""  # "initial" | "repair"
    applied: bool = False
    passed: bool = False
    timestamp: float = field(default_factory=time.time)


@dataclass
class LessonQualityScore:
    """Aggregated quality metrics for one lesson."""

    lesson_id: str
    total_applications: int = 0
    success_count: int = 0
    failure_count: int = 0
    precision: float = 1.0
    recency_weighted_precision: float = 1.0
    last_applied: float = 0.0
    flagged: bool = False

    @property
    def reliable(self) -> bool:
        return self.total_applications >= _MIN_APPLICATIONS

    @property
    def low_quality(self) -> bool:
        return self.reliable and self.precision < _AUTO_FLAG_THRESHOLD


def record_lesson_application(
    quality_log_path: str | Path,
    *,
    lesson_id: str,
    task_id: str = "",
    phase: str = "",
    applied: bool = False,
    passed: bool = False,
) -> None:
    """Append a lesson application event to the quality log.

    The quality log is a JSONL file at `quality_log_path`. Each line is one
    LessonQualityEntry serialized as JSON.
    """
    entry = LessonQualityEntry(
        lesson_id=lesson_id,
        task_id=task_id,
        phase=phase,
        applied=applied,
        passed=passed,
    )
    log_path = Path(quality_log_path)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(
                json.dumps(
                    {
                        "lesson_id": entry.lesson_id,
                        "task_id": entry.task_id,
                        "phase": entry.phase,
                        "applied": entry.applied,
                        "passed": entry.passed,
                        "timestamp": entry.timestamp,
                    },
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
                + "\n"
            )
    except OSError:
        pass  # Quality tracking is best-effort; don't fail runs for logging errors


def compute_lesson_quality_scores(
    quality_log_path: str | Path,
    lesson_ids: list[str] | None = None,
) -> dict[str, LessonQualityScore]:
    """Compute quality scores for all lessons (or specified subset).

    Reads the quality log and computes precision, recency-weighted precision,
    and flagging status for each lesson.
    """
    log_path = Path(quality_log_path)
    if not log_path.exists():
        return {}

    entries: dict[str, list[LessonQualityEntry]] = defaultdict(list)
    try:
        with open(log_path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    data = json.loads(line)
                except json.JSONDecodeError:
                    continue
                lid = data.get("lesson_id", "")
                if lesson_ids and lid not in set(lesson_ids):
                    continue
                entries[lid].append(
                    LessonQualityEntry(
                        lesson_id=lid,
                        task_id=data.get("task_id", ""),
                        phase=data.get("phase", ""),
                        applied=data.get("applied", False),
                        passed=data.get("passed", False),
                        timestamp=data.get("timestamp", time.time()),
                    )
                )
    except (OSError, json.JSONDecodeError):
        return {}

    scores: dict[str, LessonQualityScore] = {}
    now = time.time()
    for lid, lid_entries in entries.items():
        applied_entries = [e for e in lid_entries if e.applied]
        total = len(applied_entries)
        if total == 0:
            scores[lid] = LessonQualityScore(lesson_id=lid, total_applications=0)
            continue

        successes = [e for e in applied_entries if e.passed]
        failures = [e for e in applied_entries if not e.passed]
        precision = len(successes) / total if total > 0 else 1.0

        # Recency-weighted precision: recent results count more
        sorted_entries = sorted(applied_entries, key=lambda e: e.timestamp)
        weighted_success = 0.0
        weighted_total = 0.0
        for i, entry in enumerate(reversed(sorted_entries)):
            weight = _RECENCY_DECAY ** i
            weighted_total += weight
            if entry.passed:
                weighted_success += weight
        recency_weighted = weighted_success / max(weighted_total, 0.001)

        score = LessonQualityScore(
            lesson_id=lid,
            total_applications=total,
            success_count=len(successes),
            failure_count=len(failures),
            precision=round(precision, 4),
            recency_weighted_precision=round(recency_weighted, 4),
            last_applied=sorted_entries[-1].timestamp if sorted_entries else 0.0,
            flagged=precision < _AUTO_FLAG_THRESHOLD and total >= _MIN_APPLICATIONS,
        )
        scores[lid] = score

    return scores


def quality_weight_for_lesson(
    lesson_id: str,
    scores: dict[str, LessonQualityScore],
    default: float = 0.5,
) -> float:
    """Get a quality weight for lesson ranking.

    Returns a weight in [0, 1]:
    - 1.0 = high-quality lesson (consistently helps)
    - 0.0 = flagged low-quality lesson (consistently fails)
    - 0.5 = unknown (not enough data, default)
    """
    score = scores.get(lesson_id)
    if score is None or score.total_applications == 0:
        return default
    if score.flagged:
        return 0.0
    if score.reliable:
        return score.recency_weighted_precision
    # Not enough data: interpolate toward default
    alpha = score.total_applications / _MIN_APPLICATIONS
    return alpha * score.recency_weighted_precision + (1 - alpha) * default


def get_flagged_lesson_ids(scores: dict[str, LessonQualityScore]) -> list[str]:
    """Return lesson IDs that should be flagged for review/disabling."""
    return [lid for lid, score in scores.items() if score.flagged]


def all_quality_scores(quality_log_path: str | Path) -> dict[str, LessonQualityScore]:
    """Compute quality scores for all lessons in the log."""
    return compute_lesson_quality_scores(quality_log_path)
