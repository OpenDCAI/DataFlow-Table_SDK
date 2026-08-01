"""
Best-of-N candidate selection for DataFlow-Table SDK.

Generates multiple candidate scripts (with temperature/effort diversity) and
selects the best candidate based on fast pre-execution checks.

Inspired by VG-Search (NeurIPS 2025) and Surprisal-Guided Selection.

Default N=1 (off). Set DF_PROCESSING_SDK_BEST_OF_N=2 to enable.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

from .models import SDKProcessingPayload
from .execution_tracer import analyze_script_structure


SCHEMA_VERSION = "dataflow.candidate_selector.v1"


@dataclass
class CandidateScore:
    """Score for one candidate script."""

    index: int
    payload: SDKProcessingPayload | None = None
    script_text: str = ""
    compile_ok: bool = False
    has_argparse: bool = False
    has_input_output: bool = False
    block_count: int = 0
    has_merge: bool = False
    has_groupby: bool = False
    has_pivot: bool = False
    has_sort: bool = False
    self_check_count: int = 0
    assumption_count: int = 0
    total_score: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "compile_ok": self.compile_ok,
            "has_argparse": self.has_argparse,
            "has_input_output": self.has_input_output,
            "block_count": self.block_count,
            "operations": {
                "merge": self.has_merge,
                "groupby": self.has_groupby,
                "pivot": self.has_pivot,
                "sort": self.has_sort,
            },
            "self_check_count": self.self_check_count,
            "assumption_count": self.assumption_count,
            "total_score": round(self.total_score, 4),
        }


def score_candidate(
    payload: SDKProcessingPayload | None,
    script_text: str = "",
    task_features: set[str] | None = None,
) -> CandidateScore:
    """Score a candidate script using fast pre-execution checks.

    This is a lightweight filter — no sandbox execution needed.
    Scores are based on structural quality signals, not correctness.
    """
    score = CandidateScore(index=0)
    score.payload = payload
    score.script_text = script_text

    if script_text:
        # Compilation check (fastest)
        try:
            compile(script_text, "<candidate>", "exec")
            score.compile_ok = True
        except SyntaxError:
            score.compile_ok = False
            score.total_score = -100.0  # Hard reject
            return score

        # Structural checks
        script_lower = script_text.lower()
        score.has_argparse = "argparse" in script_lower and "add_argument" in script_lower
        score.has_input_output = (
            "--input" in script_text
            and "--output_path_dir" in script_text
            and ("to_csv" in script_lower or "to_excel" in script_lower or ".save(" in script_lower)
        )

        # Operation detection from script analysis
        blocks = analyze_script_structure(script_text)
        score.block_count = len(blocks)
        for block in blocks:
            op = block.get("operation", "")
            if op == "merge":
                score.has_merge = True
            elif op == "groupby":
                score.has_groupby = True
            elif op == "pivot":
                score.has_pivot = True
            elif op == "sort":
                score.has_sort = True

    if payload:
        score.self_check_count = len(payload.self_checks) if isinstance(payload.self_checks, list) else 0
        score.assumption_count = len(payload.assumptions) if isinstance(payload.assumptions, list) else 0

    # Compute total score (heuristic, fast checks only)
    score.total_score = _compute_fast_score(score, task_features or set())
    return score


def _compute_fast_score(score: CandidateScore, task_features: set[str]) -> float:
    """Compute a fast heuristic score for candidate ranking.

    This is NOT a correctness measure — it's a structural quality signal
    used to pick the best candidate before sandbox execution.
    """
    if not score.compile_ok:
        return -100.0

    points = 0.0

    # Basic execution readiness
    if score.has_argparse:
        points += 2.0
    if score.has_input_output:
        points += 2.0

    # Operation coverage: does the script have the operations the task needs?
    if "join" in task_features and score.has_merge:
        points += 1.0
    elif "join" not in task_features and score.has_merge:
        points -= 0.5  # Unnecessary merge may indicate over-engineering

    if "groupby" in task_features and score.has_groupby:
        points += 1.0
    elif "groupby" not in task_features and score.has_groupby:
        points -= 0.5

    if "pivot" in task_features and score.has_pivot:
        points += 1.0

    if "sort" in task_features and score.has_sort:
        points += 1.0

    # Self-check quality: more checks = better (up to a point)
    if score.self_check_count >= 3:
        points += 1.0
    elif score.self_check_count >= 1:
        points += 0.5

    # Assumption quality: fewer assumptions = more confident
    if score.assumption_count <= 2:
        points += 1.0
    elif score.assumption_count <= 5:
        points += 0.5
    else:
        points -= 0.5  # Too many assumptions = low confidence

    # Block count: too few blocks = missing operations, too many = over-engineered
    if 3 <= score.block_count <= 20:
        points += 1.0
    elif score.block_count > 30:
        points -= 0.5

    return points


def select_best_candidate(
    candidates: list[tuple[SDKProcessingPayload, str, dict[str, Any]]],
    task_features: set[str] | None = None,
) -> tuple[int, SDKProcessingPayload, str]:
    """Select the best candidate from Best-of-N generation.

    Args:
        candidates: List of (payload, script_text, metadata) tuples.
        task_features: Detected task features for operation coverage check.

    Returns:
        (index, payload, script_text) of the best candidate.
    """
    if len(candidates) <= 1:
        return (0, *candidates[0][:2]) if candidates else (0, None, "")

    scored: list[tuple[CandidateScore, SDKProcessingPayload, str]] = []
    for i, (payload, script_text, _) in enumerate(candidates):
        score = score_candidate(payload, script_text, task_features)
        score.index = i
        scored.append((score, payload, script_text))

    # Sort by score descending
    scored.sort(key=lambda item: item[0].total_score, reverse=True)

    best = scored[0]
    return (best[0].index, best[1], best[2])


def candidate_diversity_params(
    candidate_index: int,
    total_candidates: int,
    base_effort: str = "medium",
    base_temperature: float = 0.3,
) -> dict[str, Any]:
    """Generate diversity parameters for each candidate in Best-of-N.

    Different candidates use different effort levels and temperatures
    to increase diversity of solutions.
    """
    if total_candidates <= 1:
        return {"effort": base_effort, "temperature": base_temperature}

    # Candidate 0: base (medium effort, low temperature = focused)
    # Candidate 1: high effort, higher temperature = more exploratory
    # Candidate 2+: varying temperatures
    if candidate_index == 0:
        return {"effort": base_effort}
    elif candidate_index == 1:
        return {"effort": "high"}
    else:
        temp = base_temperature + 0.3 * candidate_index
        return {"effort": "high", "temperature": min(temp, 1.0)}
