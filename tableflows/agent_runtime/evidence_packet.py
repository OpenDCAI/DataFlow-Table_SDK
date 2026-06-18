from __future__ import annotations

import itertools
import re
from pathlib import Path
from typing import Any

import pandas as pd
from pydantic import BaseModel, ConfigDict, Field

from tableflows.contracts import OutputContract, TaskContract


FORBIDDEN_EVIDENCE_TOKENS = ("gold", "eval.py", "answer", "ground_truth", "hidden", "solution", "..", "://")


class EvidenceModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class EvidenceColumnProfile(EvidenceModel):
    name: str
    dtype: str = ""
    non_null: int = 0
    nulls: int = 0
    unique: int = 0
    sample_values: list[str] = Field(default_factory=list)


class EvidenceTableProfile(EvidenceModel):
    file: str
    rows: int = 0
    cols: int = 0
    columns: list[EvidenceColumnProfile] = Field(default_factory=list)


class ValueOverlapReport(EvidenceModel):
    left_table: str
    left_column: str
    right_table: str
    right_column: str
    overlap_ratio: float = 0.0
    left_unique: int = 0
    right_unique: int = 0
    inferred_cardinality: str = ""
    evidence: dict[str, Any] = Field(default_factory=dict)


class EvidencePacket(EvidenceModel):
    schema_version: str = "dataflow_table.evidence_packet.v1"
    input_files: list[str] = Field(default_factory=list)
    table_profiles: list[EvidenceTableProfile] = Field(default_factory=list)
    candidate_join_keys: list[dict[str, Any]] = Field(default_factory=list)
    candidate_foreign_keys: list[dict[str, Any]] = Field(default_factory=list)
    value_overlap_reports: list[ValueOverlapReport] = Field(default_factory=list)
    candidate_group_keys: list[dict[str, Any]] = Field(default_factory=list)
    candidate_numeric_columns: list[dict[str, Any]] = Field(default_factory=list)
    candidate_sort_columns: list[dict[str, Any]] = Field(default_factory=list)
    candidate_fallback_columns: list[dict[str, Any]] = Field(default_factory=list)
    output_contract_summary: dict[str, Any] = Field(default_factory=dict)
    ambiguity_warnings: list[str] = Field(default_factory=list)
    recommended_pandas_patterns: list[str] = Field(default_factory=list)
    forbidden_patterns: list[str] = Field(default_factory=list)

    def compact_for_prompt(self, *, max_overlap_reports: int = 40) -> dict[str, Any]:
        data = self.model_dump(mode="json")
        data["value_overlap_reports"] = data["value_overlap_reports"][:max_overlap_reports]
        return data


def build_evidence_packet(
    *,
    task_text: str,
    profiles: list[dict[str, Any]],
    raw_dir: str | Path | None = None,
    task_contract: TaskContract | None = None,
    output_contract: OutputContract | None = None,
) -> EvidencePacket:
    raw_path = Path(raw_dir) if raw_dir else None
    table_profiles = [_compact_table_profile(profile) for profile in profiles]
    input_files = [profile.file for profile in table_profiles]
    frames = _load_frames(raw_path, input_files)
    overlap_reports = _value_overlap_reports(frames)
    candidate_join_keys = _candidate_join_keys(overlap_reports)
    candidate_group_keys = _candidate_group_keys(table_profiles, task_text)
    candidate_numeric_columns = _candidate_numeric_columns(table_profiles, task_text)
    candidate_sort_columns = _candidate_sort_columns(table_profiles, task_text, output_contract)
    candidate_fallback_columns = _candidate_fallback_columns(table_profiles, task_text)
    ambiguity_warnings = _ambiguity_warnings(overlap_reports)
    recommended = [
        "Use pd.read_csv(input_dir / file_name) for public inputs only.",
        "Use explicit merge keys from value_overlap_reports; prefer validate= when cardinality is clear.",
        "Use stable sort_values(..., kind='mergesort') for every public sort requirement.",
        "Create derived columns before final projection, then project exact output columns.",
        "Drop helper columns introduced by mapping or priority tables before writing gt.csv.",
        "Use final assertions for output file, exact columns, and exact order.",
    ]
    if re.search(r"mapping|standardization|classification", task_text, re.I):
        recommended.append("For mapping tables, left-merge and fill unmatched values from the original source column.")
    if re.search(r"normalize|z-score|min-max|round", task_text, re.I):
        recommended.append("For numeric definitions, preserve original columns if later rules refer to original values.")
    return EvidencePacket(
        input_files=input_files,
        table_profiles=table_profiles,
        candidate_join_keys=candidate_join_keys,
        candidate_foreign_keys=[item for item in candidate_join_keys if item.get("inferred_cardinality") in {"many_to_one", "one_to_one"}],
        value_overlap_reports=overlap_reports,
        candidate_group_keys=candidate_group_keys,
        candidate_numeric_columns=candidate_numeric_columns,
        candidate_sort_columns=candidate_sort_columns,
        candidate_fallback_columns=candidate_fallback_columns,
        output_contract_summary=_output_summary(output_contract),
        ambiguity_warnings=ambiguity_warnings,
        recommended_pandas_patterns=recommended,
        forbidden_patterns=list(FORBIDDEN_EVIDENCE_TOKENS),
    )


def validate_evidence_packet_public(packet: EvidencePacket) -> None:
    payload = packet.model_dump(mode="json", exclude={"forbidden_patterns"})
    text = json_dumps(payload)
    lowered = text.lower()
    bad = [token for token in FORBIDDEN_EVIDENCE_TOKENS if token not in {"answer", ".."} and token in lowered]
    if "../" in lowered or "..\\" in lowered:
        bad.append("path_traversal")
    if bad:
        raise ValueError(f"EvidencePacket contains forbidden references: {bad}")


def json_dumps(payload: Any) -> str:
    import json

    return json.dumps(payload, ensure_ascii=False, sort_keys=True)


def _compact_table_profile(profile: dict[str, Any]) -> EvidenceTableProfile:
    columns = []
    for col in profile.get("columns", []) or []:
        columns.append(
            EvidenceColumnProfile(
                name=str(col.get("name") or ""),
                dtype=str(col.get("dtype") or ""),
                non_null=int(col.get("non_null") or 0),
                nulls=int(col.get("nulls") or 0),
                unique=int(col.get("unique") or 0),
                sample_values=[str(value)[:120] for value in col.get("sample_values", []) or []],
            )
        )
    return EvidenceTableProfile(
        file=str(profile.get("file") or ""),
        rows=int(profile.get("rows") or 0),
        cols=int(profile.get("cols") or len(columns)),
        columns=columns,
    )


def _load_frames(raw_dir: Path | None, input_files: list[str]) -> dict[str, pd.DataFrame]:
    frames: dict[str, pd.DataFrame] = {}
    if raw_dir is None:
        return frames
    for file_name in input_files:
        if _unsafe_name(file_name):
            continue
        path = raw_dir / file_name
        if not path.is_file():
            continue
        try:
            frames[file_name] = pd.read_csv(path)
        except Exception:
            continue
    return frames


def _value_overlap_reports(frames: dict[str, pd.DataFrame]) -> list[ValueOverlapReport]:
    reports: list[ValueOverlapReport] = []
    for left_name, right_name in itertools.combinations(sorted(frames), 2):
        left = frames[left_name]
        right = frames[right_name]
        for left_col in left.columns:
            for right_col in right.columns:
                if not _likely_key_pair(str(left_col), str(right_col)):
                    continue
                left_values = set(left[left_col].dropna().astype(str))
                right_values = set(right[right_col].dropna().astype(str))
                if not left_values or not right_values:
                    continue
                overlap = len(left_values & right_values) / max(1, min(len(left_values), len(right_values)))
                if overlap < 0.2:
                    continue
                cardinality = _cardinality(left, right, str(left_col), str(right_col))
                reports.append(
                    ValueOverlapReport(
                        left_table=left_name,
                        left_column=str(left_col),
                        right_table=right_name,
                        right_column=str(right_col),
                        overlap_ratio=round(float(overlap), 4),
                        left_unique=len(left_values),
                        right_unique=len(right_values),
                        inferred_cardinality=cardinality,
                        evidence={"shared_value_count": len(left_values & right_values)},
                    )
                )
    reports.sort(key=lambda item: (-item.overlap_ratio, item.left_table, item.right_table, item.left_column, item.right_column))
    return reports[:80]


def _candidate_join_keys(reports: list[ValueOverlapReport]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for report in reports[:40]:
        out.append(
            {
                "left_table": report.left_table,
                "right_table": report.right_table,
                "left_key": report.left_column,
                "right_key": report.right_column,
                "overlap_ratio": report.overlap_ratio,
                "inferred_cardinality": report.inferred_cardinality,
            }
        )
    return out


def _candidate_group_keys(profiles: list[EvidenceTableProfile], task_text: str) -> list[dict[str, Any]]:
    out = []
    for profile in profiles:
        for col in profile.columns:
            mentioned = _mentioned(col.name, task_text)
            if col.unique and profile.rows and col.unique <= max(20, profile.rows // 3):
                out.append({"table": profile.file, "column": col.name, "unique": col.unique, "mentioned": mentioned})
    return out[:40]


def _candidate_numeric_columns(profiles: list[EvidenceTableProfile], task_text: str) -> list[dict[str, Any]]:
    out = []
    for profile in profiles:
        for col in profile.columns:
            dtype = col.dtype.lower()
            if "int" in dtype or "float" in dtype or "number" in dtype or _mentioned(col.name, task_text):
                if _looks_numeric_name(col.name) or "int" in dtype or "float" in dtype:
                    out.append({"table": profile.file, "column": col.name, "dtype": col.dtype, "mentioned": _mentioned(col.name, task_text)})
    return out[:60]


def _candidate_sort_columns(profiles: list[EvidenceTableProfile], task_text: str, output_contract: OutputContract | None) -> list[dict[str, Any]]:
    columns = []
    if output_contract:
        for rule in output_contract.sort_keys or []:
            if rule.get("column"):
                columns.append({"source": "output_contract", "column": rule.get("column"), "direction": rule.get("direction")})
    for profile in profiles:
        for col in profile.columns:
            lowered = col.name.lower()
            if _mentioned(col.name, task_text) and re.search(r"sort|order|ascending|descending", task_text, re.I):
                columns.append({"source": "task_text", "table": profile.file, "column": col.name})
            elif any(token in lowered for token in ["rank", "year", "priority", "order"]):
                columns.append({"source": "name_heuristic", "table": profile.file, "column": col.name})
    return _dedupe_dicts(columns)[:60]


def _candidate_fallback_columns(profiles: list[EvidenceTableProfile], task_text: str) -> list[dict[str, Any]]:
    if not re.search(r"missing|null|fallback|fill", task_text, re.I):
        return []
    out = []
    for profile in profiles:
        for col in profile.columns:
            if col.nulls > 0 or _mentioned(col.name, task_text):
                out.append({"table": profile.file, "column": col.name, "nulls": col.nulls, "mentioned": _mentioned(col.name, task_text)})
    return out[:40]


def _output_summary(output_contract: OutputContract | None) -> dict[str, Any]:
    if output_contract is None:
        return {}
    return {
        "output_path": output_contract.output_path,
        "expected_columns": list(output_contract.expected_columns),
        "exact_column_order": output_contract.exact_column_order,
        "allowed_extra_columns": output_contract.allowed_extra_columns,
        "sort_keys": output_contract.sort_keys,
        "rounding": output_contract.rounding,
    }


def _ambiguity_warnings(reports: list[ValueOverlapReport]) -> list[str]:
    warnings: list[str] = []
    grouped: dict[tuple[str, str], int] = {}
    for report in reports:
        key = (report.left_table, report.right_table)
        grouped[key] = grouped.get(key, 0) + 1
    for (left, right), count in grouped.items():
        if count > 3:
            warnings.append(f"multiple plausible join keys between {left} and {right}: {count}")
    return warnings


def _likely_key_pair(left_col: str, right_col: str) -> bool:
    left = _normalize_name(left_col)
    right = _normalize_name(right_col)
    if left == right:
        return True
    if any(token in left for token in ["id", "name", "rank", "year", "region", "category", "industry", "gender", "race", "city", "type"]):
        if any(token in right for token in left.split("_") if token):
            return True
    if left.startswith("original_") and left.removeprefix("original_") in right:
        return True
    if right.startswith("original_") and right.removeprefix("original_") in left:
        return True
    return False


def _cardinality(left: pd.DataFrame, right: pd.DataFrame, left_col: str, right_col: str) -> str:
    left_unique = not left[left_col].duplicated().any()
    right_unique = not right[right_col].duplicated().any()
    if left_unique and right_unique:
        return "one_to_one"
    if left_unique and not right_unique:
        return "one_to_many"
    if not left_unique and right_unique:
        return "many_to_one"
    return "many_to_many"


def _mentioned(column: str, task_text: str) -> bool:
    return bool(re.search(rf"(?<![A-Za-z0-9_.]){re.escape(column)}(?![A-Za-z0-9_.])", task_text, re.I))


def _looks_numeric_name(column: str) -> bool:
    lowered = column.lower()
    return any(token in lowered for token in ["age", "year", "worth", "amount", "score", "rank", "count", "total", "price", "rate", "priority"])


def _normalize_name(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", value.lower()).strip("_")


def _unsafe_name(value: str) -> bool:
    lowered = value.lower()
    return any(token in lowered for token in FORBIDDEN_EVIDENCE_TOKENS) or Path(value).name != value


def _dedupe_dicts(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    seen = set()
    for item in items:
        key = tuple(sorted((str(k), str(v)) for k, v in item.items()))
        if key in seen:
            continue
        seen.add(key)
        out.append(item)
    return out
