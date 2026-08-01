"""Public-profile query planning for table joins.

The planner is deliberately conservative: it estimates cardinality from
public row counts and distinct counts, but never changes the public join key
contract or invents a deduplication rule.
"""

from __future__ import annotations

import re
from typing import Any


_INPUT_RE = re.compile(r"\binput(?P<index>\d+)\b", re.IGNORECASE)
_COLUMN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*$")


def _profiles(data_profiling: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    raw = data_profiling if isinstance(data_profiling, dict) else {}
    values = raw.get("inputs")
    items = values if isinstance(values, list) else []
    result: dict[str, dict[str, Any]] = {}
    for index, item in enumerate(items, start=1):
        if not isinstance(item, dict):
            continue
        path = str(item.get("path") or f"input{index}.csv")
        name = path.replace("\\", "/").rsplit("/", 1)[-1]
        stem = name.rsplit(".", 1)[0]
        result[stem.casefold()] = item
        result[name.casefold()] = item
    return result


def _input_from_context(task: str, position: int, direction: int) -> str:
    matches = list(_INPUT_RE.finditer(task, 0, position))
    if direction > 0:
        matches = list(_INPUT_RE.finditer(task, position))
    if not matches:
        return ""
    return f"input{matches[-1].group('index')}"


def _key_mentions(task: str) -> list[dict[str, str]]:
    mentions: list[dict[str, str]] = []
    seen: set[tuple[str, str, str, str]] = set()
    join_spans = list(re.finditer(r"\b(?:join|merge|match|lookup)\b", task, re.IGNORECASE))
    for join in join_spans:
        start = max(0, join.start() - 180)
        end = min(len(task), join.end() + 260)
        clause = task[start:end]
        left_input = _input_from_context(task, join.start(), -1)
        right_input = _input_from_context(task, join.end(), 1)
        pairs: list[tuple[str, str]] = []
        for match in re.finditer(
            r"\b([A-Za-z_][A-Za-z0-9_.]*)\s*(?:=|to)\s*([A-Za-z_][A-Za-z0-9_.]*)\b",
            clause,
        ):
            left, right = match.groups()
            if left.casefold().startswith("input") or right.casefold().startswith("input"):
                continue
            pairs.append((left, right))
        if not pairs:
            for match in re.finditer(
                r"\b(?:on|using|based\s+on)\s+(?:the\s+)?"
                r"([A-Za-z_][A-Za-z0-9_.]*)\s*(?:field|column)?\b",
                clause,
                re.IGNORECASE,
            ):
                key = match.group(1)
                if key.casefold() not in {"the", "result", "records", "record"}:
                    pairs.append((key, key))
        for left, right in pairs[:4]:
            marker = (left_input.casefold(), right_input.casefold(), left.casefold(), right.casefold())
            if marker in seen:
                continue
            seen.add(marker)
            mentions.append(
                {
                    "left_input": left_input,
                    "right_input": right_input,
                    "left_key": left,
                    "right_key": right,
                    "public_phrase": clause.strip()[:260],
                }
            )
    return mentions


def _profile_for(profiles: dict[str, dict[str, Any]], name: str) -> dict[str, Any]:
    return profiles.get(name.casefold()) or {}


def _key_stats(profile: dict[str, Any], key: str) -> dict[str, Any]:
    shape = profile.get("shape") if isinstance(profile.get("shape"), list) else []
    rows = int(shape[0]) if shape and str(shape[0]).lstrip("-").isdigit() else 0
    columns = {str(column).casefold() for column in profile.get("columns") or []}
    unique_counts = profile.get("unique_counts") if isinstance(profile.get("unique_counts"), dict) else {}
    raw_unique = next((value for name, value in unique_counts.items() if str(name).casefold() == key.casefold()), None)
    try:
        unique = int(raw_unique) if raw_unique is not None else 0
    except (TypeError, ValueError):
        unique = 0
    present = key.casefold() in columns
    ratio = (unique / rows) if rows and unique else 0.0
    return {
        "key": key,
        "present": present,
        "rows": rows,
        "distinct": unique,
        "uniqueness_ratio": round(ratio, 4),
        "max_duplicate_factor": round(rows / unique, 4) if unique else None,
    }

def _candidate(
    left_name: str,
    right_name: str,
    left_key: str,
    right_key: str,
    left_profile: dict[str, Any],
    right_profile: dict[str, Any],
    public_phrase: str,
) -> dict[str, Any]:
    left = _key_stats(left_profile, left_key)
    right = _key_stats(right_profile, right_key)
    left_rows = max(1, int(left["rows"]))
    right_rows = max(1, int(right["rows"]))
    if left["distinct"] and right["distinct"]:
        estimated = int(round(left_rows * right_rows / max(left["distinct"], right["distinct"])))
    else:
        estimated = 0
    both_non_unique = bool(
        left["max_duplicate_factor"]
        and right["max_duplicate_factor"]
        and left["max_duplicate_factor"] > 1.25
        and right["max_duplicate_factor"] > 1.25
    )
    high_risk = both_non_unique or (estimated and estimated > max(left_rows, right_rows) * 2)
    if not left["present"] or not right["present"]:
        risk = "unavailable"
    elif high_risk:
        risk = "high"
    elif estimated and estimated > max(left_rows, right_rows):
        risk = "medium"
    else:
        risk = "low" if left["distinct"] and right["distinct"] else "unknown"
    return {
        "left_input": left_name,
        "right_input": right_name,
        "left_key": left_key,
        "right_key": right_key,
        "public_phrase": public_phrase,
        "left_key_stats": left,
        "right_key_stats": right,
        "estimated_inner_rows": estimated,
        "risk": risk,
        "recommendation": (
            "inspect overlap and duplicate-key multiplicity before executing; keep the public key contract"
            if risk == "high"
            else "normalize key representations before joining and record before/after row counts"
            if risk in {"medium", "unknown"}
            else "direct merge is plausible; verify the public key and row-count invariant"
        ),
    }


def build_join_optimizer_plan(
    *,
    task_objective: str,
    data_profiling: dict[str, Any] | None,
) -> dict[str, Any]:
    """Build a compact, public-only join plan for the code-generation prompt."""

    profiles = _profiles(data_profiling)
    if not profiles or not re.search(r"\b(?:join|merge|match|lookup)\b", task_objective or "", re.IGNORECASE):
        return {
            "schema_version": "dataflow.sdk_join_optimizer_plan.v1",
            "stage": "pre_generation",
            "available": False,
            "reason": "no_profiled_join_operation",
            "candidates": [],
        }

    candidates: list[dict[str, Any]] = []
    mentions = _key_mentions(task_objective or "")
    for mention in mentions:
        left_name = mention.get("left_input") or ""
        right_name = mention.get("right_input") or ""
        if not left_name or not right_name or left_name.casefold() == right_name.casefold():
            continue
        left_profile = _profile_for(profiles, left_name)
        right_profile = _profile_for(profiles, right_name)
        if not left_profile or not right_profile:
            continue
        candidates.append(
            _candidate(
                left_name,
                right_name,
                mention["left_key"],
                mention["right_key"],
                left_profile,
                right_profile,
                mention["public_phrase"],
            )
        )

    profile_items: list[tuple[str, dict[str, Any]]] = []
    for name, profile in profiles.items():
        if name.endswith(".csv"):
            stem = name.rsplit(".", 1)[0]
            if not any(existing == stem for existing, _ in profile_items):
                profile_items.append((stem, profile))
    for index, (left_name, left_profile) in enumerate(profile_items):
        for right_name, right_profile in profile_items[index + 1 :]:
            left_columns = {str(column).casefold(): str(column) for column in left_profile.get("columns") or []}
            right_columns = {str(column).casefold(): str(column) for column in right_profile.get("columns") or []}
            for normalized in sorted(set(left_columns) & set(right_columns))[:8]:
                candidates.append(
                    _candidate(
                        left_name,
                        right_name,
                        left_columns[normalized],
                        right_columns[normalized],
                        left_profile,
                        right_profile,
                        "same public column name candidate",
                    )
                )

    unique_candidates: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str, str]] = set()
    for item in candidates:
        marker = (
            str(item["left_input"]).casefold(),
            str(item["right_input"]).casefold(),
            str(item["left_key"]).casefold(),
            str(item["right_key"]).casefold(),
        )
        if marker not in seen:
            seen.add(marker)
            unique_candidates.append(item)
    unique_candidates.sort(key=lambda item: {"low": 0, "medium": 1, "unknown": 2, "high": 3, "unavailable": 4}.get(item["risk"], 5))
    high_risk = [item for item in unique_candidates if item["risk"] == "high"]
    return {
        "schema_version": "dataflow.sdk_join_optimizer_plan.v1",
        "stage": "pre_generation",
        "available": True,
        "method": "public_profile_row_count_distinct_count_estimate",
        "candidate_count": len(unique_candidates),
        "candidates": unique_candidates[:24],
        "high_risk_candidate_count": len(high_risk),
        "before_code_actions": [
            "list every public join with left/right input, exact public keys, join type, and expected row-set semantics",
            "compare candidate key distinct counts and estimated multiplicity before selecting a merge path",
            "for high-risk keys, inspect overlap and duplicate-key payload before materializing the merge",
            "add before/after row-count logging and an explosion guard to every merge",
        ],
        "invariants": [
            "public join keys are authoritative; the optimizer cannot add unstated keys",
            "deduplication and occurrence pairing require public evidence",
            "a high estimated cardinality is a warning to change execution order or aggregate first, not permission to alter semantics",
        ],
    }
