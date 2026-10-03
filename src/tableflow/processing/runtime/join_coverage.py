from __future__ import annotations

import itertools
import json
import re
from pathlib import Path
from typing import Any

import pandas as pd


def build_public_join_coverage_report(
    *,
    task_objective: str,
    script_text: str = "",
    executable_script_path: str | Path | None = None,
    workspace_dir: str | Path | None = None,
    max_candidate_pairs: int = 20,
) -> dict[str, Any]:
    """Build public-only evidence for task-mentioned CSV merge inputs.

    The report is intentionally deterministic and gold-free. It is meant to
    explain whether a public merge requirement has enough observable evidence
    for an agent to claim a rowset/payload no-op.
    """
    workspace = _resolve_workspace(workspace_dir, executable_script_path)
    required_groups = _public_merge_input_groups(task_objective)
    loaded_inputs = _loaded_csv_input_names(script_text)
    existing_inputs = _workspace_csv_inputs(workspace) if workspace else []
    report: dict[str, Any] = {
        "schema_version": "dataflow.sdk_join_coverage.v1",
        "available": bool(workspace),
        "workspace": str(workspace) if workspace else "",
        "required_groups": required_groups,
        "loaded_inputs": sorted(loaded_inputs),
        "existing_public_csv_inputs": existing_inputs,
        "loads_all_required_merge_inputs": True,
        "groups": [],
        "notes": [],
    }
    if not workspace:
        report["notes"].append("workspace_not_found")
        return report
    if not required_groups:
        report["notes"].append("no_public_merge_input_groups_detected")
        return report

    for group in required_groups:
        inputs = list(group.get("inputs") or [])
        missing_loaded = sorted(set(inputs) - loaded_inputs)
        missing_files = sorted(input_name for input_name in inputs if not (workspace / input_name).is_file())
        if missing_loaded:
            report["loads_all_required_merge_inputs"] = False
        group_report: dict[str, Any] = {
            "segment": group.get("segment") or "",
            "inputs": inputs,
            "missing_loaded_inputs": missing_loaded,
            "missing_files": missing_files,
            "pair_evidence": [],
        }
        for left_name, right_name in itertools.combinations(inputs, 2):
            if len(group_report["pair_evidence"]) >= max_candidate_pairs:
                break
            pair = _pair_coverage(workspace / left_name, workspace / right_name)
            if pair:
                group_report["pair_evidence"].append(pair)
        report["groups"].append(group_report)
    return report


def compact_join_coverage_for_prompt(report: dict[str, Any], *, max_pairs: int = 4) -> dict[str, Any]:
    """Return a small repair-context view of a coverage report."""
    compact = {
        "available": bool(report.get("available")),
        "loads_all_required_merge_inputs": bool(report.get("loads_all_required_merge_inputs")),
        "required_groups": [],
    }
    for group in report.get("groups") or []:
        pair_evidence = []
        for pair in list(group.get("pair_evidence") or [])[:max_pairs]:
            candidate = (pair.get("candidate_keys") or [{}])[0]
            pair_evidence.append(
                {
                    "left": pair.get("left"),
                    "right": pair.get("right"),
                    "best_key_columns": candidate.get("columns") or [],
                    "left_rows": pair.get("left_rows"),
                    "right_rows": pair.get("right_rows"),
                    "left_unmatched_rows": candidate.get("left_unmatched_rows"),
                    "right_unmatched_rows": candidate.get("right_unmatched_rows"),
                    "right_duplicate_key_rows": candidate.get("right_duplicate_key_rows"),
                    "right_payload_columns": candidate.get("right_payload_columns") or [],
                    "safe_left_preserve_noop": candidate.get("safe_left_preserve_noop"),
                }
            )
        compact["required_groups"].append(
            {
                "inputs": group.get("inputs") or [],
                "missing_loaded_inputs": group.get("missing_loaded_inputs") or [],
                "pair_evidence": pair_evidence,
            }
        )
    return compact


def _resolve_workspace(workspace_dir: str | Path | None, executable_script_path: str | Path | None) -> Path | None:
    if workspace_dir:
        path = Path(workspace_dir)
        return path if path.is_dir() else None
    if not executable_script_path:
        return None
    script_path = Path(executable_script_path)
    for parent in [script_path.parent, *script_path.parents]:
        for directory_name in ("w", "workspace"):
            candidate = parent / directory_name
            if candidate.is_dir():
                return candidate
    return None


def _workspace_csv_inputs(workspace: Path) -> list[str]:
    return sorted(path.name for path in workspace.glob("input*.csv") if path.is_file())


def _public_merge_input_groups(task_objective: str) -> list[dict[str, Any]]:
    groups: list[dict[str, Any]] = []
    for segment in re.split(r"[\n.;]+", (task_objective or "").lower()):
        if not any(word in segment for word in ("merge", "join", "combine")):
            continue
        inputs = sorted({f"input{match.group(1)}.csv" for match in re.finditer(r"\binput\s*(\d+)\b", segment)})
        if len(inputs) >= 2:
            groups.append({"segment": segment.strip(), "inputs": inputs})
        elif len(inputs) == 1:
            groups.append({"segment": segment.strip(), "inputs": inputs})
    return groups


def _loaded_csv_input_names(script_text: str) -> set[str]:
    loaded: set[str] = set()
    for match in re.finditer(
        r"pd\.read_csv\([^)]*(?:files|mapping)?\s*\[?\s*['\"](?P<input>input\d+\.csv)['\"]",
        script_text or "",
        flags=re.IGNORECASE,
    ):
        loaded.add(match.group("input").lower())
    for match in re.finditer(
        r"pd\.read_csv\([^)]*['\"](?P<input>input\d+\.csv)['\"]",
        script_text or "",
        flags=re.IGNORECASE,
    ):
        loaded.add(match.group("input").lower())
    for match in re.finditer(
        r"\b[A-Za-z_]\w*\s*\[\s*['\"](?P<input>input\d+\.csv)['\"]\s*\]",
        script_text or "",
        flags=re.IGNORECASE,
    ):
        loaded.add(match.group("input").lower())
    return loaded


def _pair_coverage(left_path: Path, right_path: Path) -> dict[str, Any]:
    try:
        left = pd.read_csv(left_path)
        right = pd.read_csv(right_path)
    except Exception as exc:
        return {
            "left": left_path.name,
            "right": right_path.name,
            "load_error": repr(exc),
            "candidate_keys": [],
        }
    common_columns = _ordered_common_columns(left.columns, right.columns)
    candidate_keys = _candidate_key_sets(common_columns)
    return {
        "left": left_path.name,
        "right": right_path.name,
        "left_rows": int(len(left)),
        "right_rows": int(len(right)),
        "left_columns": [str(column) for column in left.columns],
        "right_columns": [str(column) for column in right.columns],
        "candidate_keys": [_coverage_for_keys(left, right, keys) for keys in candidate_keys],
    }


def _ordered_common_columns(left_columns: pd.Index, right_columns: pd.Index) -> list[str]:
    right_by_norm = {_normalize_column(str(column)): str(column) for column in right_columns}
    common: list[str] = []
    for column in left_columns:
        left_name = str(column)
        if _normalize_column(left_name) in right_by_norm:
            common.append(left_name)
    return common


def _candidate_key_sets(common_columns: list[str]) -> list[list[str]]:
    if not common_columns:
        return []
    scored = sorted(common_columns, key=lambda column: (_key_column_rank(column), _normalize_column(column)))
    candidates: list[list[str]] = [[column] for column in scored[:8]]
    key_like = [column for column in scored if _key_column_rank(column) <= 1]
    if len(key_like) >= 2:
        candidates.insert(0, key_like[: min(3, len(key_like))])
    if len(scored) >= 2 and scored[:2] not in candidates:
        candidates.append(scored[:2])
    return _dedupe_key_sets(candidates)[:8]


def _coverage_for_keys(left: pd.DataFrame, right: pd.DataFrame, keys: list[str]) -> dict[str, Any]:
    right_lookup = {_normalize_column(str(column)): str(column) for column in right.columns}
    right_keys = [right_lookup.get(_normalize_column(key), key) for key in keys]
    left_key_frame = left[keys].copy()
    right_key_frame = right[right_keys].copy()
    left_key_frame.columns = [str(column) for column in keys]
    right_key_frame.columns = [str(column) for column in keys]
    right_distinct = right_key_frame.drop_duplicates()
    left_distinct = left_key_frame.drop_duplicates()
    left_probe = left_key_frame.merge(right_distinct.assign(__matched=True), on=keys, how="left")
    right_probe = right_key_frame.merge(left_distinct.assign(__matched=True), on=keys, how="left")
    inner_rows = int(left_key_frame.merge(right_key_frame, on=keys, how="inner").shape[0])
    right_payload = [str(column) for column in right.columns if str(column) not in set(right_keys)]
    right_duplicate_key_rows = int(len(right_key_frame) - len(right_distinct))
    left_unmatched_rows = int(left_probe["__matched"].isna().sum())
    right_unmatched_rows = int(right_probe["__matched"].isna().sum())
    return {
        "columns": [str(column) for column in keys],
        "left_unique_keys": int(len(left_distinct)),
        "right_unique_keys": int(len(right_distinct)),
        "inner_join_rows": inner_rows,
        "left_unmatched_rows": left_unmatched_rows,
        "right_unmatched_rows": right_unmatched_rows,
        "right_duplicate_key_rows": right_duplicate_key_rows,
        "right_payload_columns": right_payload[:20],
        "safe_left_preserve_noop": bool(left_unmatched_rows == 0 and right_duplicate_key_rows == 0),
    }


def _key_column_rank(column: str) -> int:
    normalized = _normalize_column(column)
    if (
        normalized in {"id", "key", "name", "idnum"}
        or normalized.startswith("id")
        or normalized.endswith("_id")
        or normalized.endswith("_key")
    ):
        return 0
    if any(token in normalized for token in ("id", "key", "name", "rank", "year", "date", "precinct")):
        return 1
    return 2


def _normalize_column(column: str) -> str:
    normalized = re.sub(r"[^a-z0-9]+", "_", column.lower()).strip("_")
    return re.sub(r"_+", "_", normalized)


def _dedupe_key_sets(candidates: list[list[str]]) -> list[list[str]]:
    seen: set[str] = set()
    result: list[list[str]] = []
    for keys in candidates:
        marker = json.dumps([_normalize_column(key) for key in keys])
        if marker in seen:
            continue
        seen.add(marker)
        result.append(keys)
    return result
