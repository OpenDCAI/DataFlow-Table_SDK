"""Claude SDK MCP wrappers around the migrated extraction core utilities."""

from __future__ import annotations

import json
import itertools
from collections import Counter, defaultdict
from functools import lru_cache
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import pandas as pd
import duckdb
import requests
from claude_agent_sdk import create_sdk_mcp_server, tool

from tableflow.extraction.config import IMAGE_EXTS
from tableflow.extraction.core.error_utils import classify_error
from tableflow.extraction.core.native_engine import (
    load_native_tables,
    sql_dialect_for_datasources,
)
from tableflow.extraction.core.planning import analyze_question
from tableflow.extraction.core.sampling import representative_values
from tableflow.extraction.core.measured_context import observed_integer_sequence
from tableflow.extraction.core.retrieval import build_retrieval_context
from tableflow.extraction.core.routing import route_query
from tableflow.extraction.core.schema import build_schema_context
from tableflow.extraction.core.tooling import execute_sql_payload
from tableflow.extraction.core.validation import validate_candidate_sql
from tableflow.extraction.core.query_contract import inspect_query_contract
from tableflow.extraction.core.evidence_quality import (
    join_sample_evidence, join_structure_bonus, named_query_dependencies, sample_key_profile,
    normalized_key_expression,
    join_name_prior,
)
from tableflow.extraction.core.result_checks import inspect_null_origins, inspect_required_nulls
from tableflow.extraction.core.metric_equations import inspect_documented_metrics
from tableflow.extraction.tools.vision import (
    VISION_MODEL,
    describe_image as _describe_image,
    extract_image_table_structured as _extract_image_table_structured,
    image_metadata as _image_metadata,
)


def _ok(payload: Dict[str, Any]) -> Dict[str, Any]:
    return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, default=str)}]}


def _err(payload: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, default=str)}],
        "isError": True,
    }


def _safe_name(name: str) -> str:
    cleaned = re.sub(r"\W+", "_", str(name or "table")).strip("_")
    return cleaned or "table"


def _json_compact(payload: Dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, default=str, separators=(",", ":"))


def _preview_rows(rows: List[Dict[str, Any]], limit: int) -> List[Dict[str, Any]]:
    return rows[: max(0, limit)]


def _parse_tool_content(response: Dict[str, Any]) -> Dict[str, Any]:
    try:
        content = response.get("content") or []
        if not content:
            return {}
        text = str((content[0] or {}).get("text") or "")
        parsed = json.loads(text) if text else {}
        return parsed if isinstance(parsed, dict) else {"value_type": type(parsed).__name__}
    except Exception:
        return {"parse_error": True}


def _summarize_tool_payload(payload: Dict[str, Any]) -> Dict[str, Any]:
    summary: Dict[str, Any] = {}
    for key in (
        "success",
        "error_type",
        "row_count",
        "columns",
        "warnings",
        "repair_reason",
        "fairness_note",
        "requested_aspects",
    ):
        if key in payload:
            value = payload[key]
            if isinstance(value, list):
                summary[key] = value[:5]
                summary[f"{key}_count"] = len(value)
            else:
                summary[key] = value
    if "candidates" in payload and isinstance(payload["candidates"], list):
        candidates = payload["candidates"]
        summary["candidate_count"] = len(candidates)
        summary["top_candidates"] = candidates[:3]
    if "predicate_requirements" in payload and isinstance(payload["predicate_requirements"], list):
        summary["predicate_requirement_count"] = len(payload["predicate_requirements"])
        summary["predicate_requirements"] = payload["predicate_requirements"][:5]
    if "predicate_candidates" in payload and isinstance(payload["predicate_candidates"], list):
        candidates = payload["predicate_candidates"]
        summary["predicate_candidate_count"] = len(candidates)
        summary["top_predicate_candidates"] = candidates[:5]
    if "coverage_summary" in payload and isinstance(payload["coverage_summary"], dict):
        summary["coverage_summary"] = payload["coverage_summary"]
    if "semantic_judge" in payload and isinstance(payload["semantic_judge"], dict):
        judge = payload["semantic_judge"]
        summary["semantic_judge"] = {
            key: judge.get(key)
            for key in ("mode", "applied", "error", "input_tokens", "output_tokens", "cost")
            if key in judge
        }
    if "uncertain_candidates" in payload and isinstance(payload["uncertain_candidates"], list):
        uncertain = payload["uncertain_candidates"]
        summary["uncertain_candidate_count"] = len(uncertain)
        summary["top_uncertain_candidates"] = uncertain[:3]
    if "ranked_datasources" in payload and isinstance(payload["ranked_datasources"], list):
        ranked = payload["ranked_datasources"]
        summary["ranked_count"] = len(ranked)
        summary["top_ranked"] = ranked[:5]
    if "join_hints" in payload and isinstance(payload["join_hints"], list):
        summary["join_hint_count"] = len(payload["join_hints"])
        summary["join_hints"] = payload["join_hints"][:5]
    if "diagnosis" in payload and isinstance(payload["diagnosis"], list):
        summary["diagnosis"] = payload["diagnosis"][:5]
        summary["diagnosis_count"] = len(payload["diagnosis"])
    if "blocking_issues" in payload and isinstance(payload["blocking_issues"], list):
        summary["blocking_issues"] = payload["blocking_issues"][:5]
        summary["blocking_issue_count"] = len(payload["blocking_issues"])
    if "risk_level" in payload:
        summary["risk_level"] = payload.get("risk_level")
    if "suggested_fix" in payload:
        summary["suggested_fix"] = str(payload.get("suggested_fix") or "")[:300]
    if "selected_datasource_set" in payload and isinstance(payload["selected_datasource_set"], list):
        summary["selected_datasource_set"] = payload["selected_datasource_set"][:5]
    if "schema_text" in payload:
        summary["schema_text_chars"] = len(str(payload.get("schema_text") or ""))
    if "tables" in payload and isinstance(payload["tables"], list):
        summary["table_count"] = len(payload["tables"])
    if "error" in payload:
        summary["error"] = str(payload.get("error") or "")[:240]
    return summary


def _summarize_tool_args(args: Dict[str, Any]) -> Dict[str, Any]:
    summary: Dict[str, Any] = {}
    if "sql" in args:
        sql = str(args.get("sql") or "")
        summary["sql"] = sql[:500]
        summary["sql_chars"] = len(sql)
    for key, value in args.items():
        if key == "sql":
            continue
        if isinstance(value, (str, int, float, bool)) or value is None:
            summary[key] = value
        elif isinstance(value, list):
            if key == "aspects" and all(isinstance(item, str) for item in value):
                summary[key] = value[:12]
            else:
                summary[key] = {"type": "list", "len": len(value)}
        elif isinstance(value, dict):
            summary[key] = {"type": "dict", "keys": list(value.keys())[:10]}
        else:
            summary[key] = {"type": type(value).__name__}
    return summary


def _nullable_boolean_observation(series: pd.Series, *, sample_values: int) -> Dict[str, Any] | None:
    if sample_values <= 0 or not (pd.api.types.is_bool_dtype(series.dtype) or series.dtype == object):
        return None
    missing = int(series.isna().sum())
    if not missing:
        return None
    present = series.dropna()
    if not pd.api.types.is_bool_dtype(series.dtype) and pd.api.types.infer_dtype(present, skipna=True) != 'boolean':
        return None
    true_count = int(present.eq(True).sum())
    return {'observed_rows': len(series), 'true': true_count, 'false': len(present) - true_count,
            'null': missing, 'scope': 'observed_loaded_rows_only'}


def _column_profile(df: pd.DataFrame, *, sample_values: int) -> List[Dict[str, Any]]:
    profiles: List[Dict[str, Any]] = []
    for column in df.columns:
        series = df[column]
        item: Dict[str, Any] = {"name": str(column), "dtype": str(series.dtype)}
        values = representative_values(series, sample_values)
        if values:
            item["sample_values"] = values
        boolean_domain = _nullable_boolean_observation(series, sample_values=sample_values)
        if boolean_domain is not None:
            item['observed_boolean_domain'] = boolean_domain
        if _dirty_name_score(str(column)) >= 2:
            sequence = observed_integer_sequence(series)
            if sequence:
                item['observed_integer_sequence'] = sequence
        profiles.append(item)
    return profiles


def _semantic_hints(spec: Dict[str, Any]) -> List[Dict[str, str]]:
    hints = spec.get("column_hints")
    if not isinstance(hints, list):
        return []
    cleaned: List[Dict[str, str]] = []
    for hint in hints:
        if not isinstance(hint, dict):
            continue
        meaning = str(hint.get("meaning") or "").strip()
        column = str(hint.get("column") or "").strip()
        if meaning and column:
            cleaned.append({"meaning": meaning, "column": column})
    return cleaned


def _is_image_spec(spec: Dict[str, Any]) -> bool:
    """Return True when a datasource spec refers to an image file."""
    if str(spec.get("type", "")).lower() == "image":
        return True
    connection_config = spec.get("connection_config") or {}
    file_path = str(connection_config.get("file_path") or "")
    return bool(file_path) and Path(file_path).suffix.lower() in IMAGE_EXTS


def _image_spec_path(spec: Dict[str, Any]) -> str:
    connection_config = spec.get("connection_config") or {}
    return str(connection_config.get("file_path") or connection_config.get("path") or "")


def _safe_path(path: str) -> Optional[Path]:
    """Resolve a path and return it only when it exists on disk."""
    try:
        p = Path(path).expanduser()
    except Exception:
        return None
    return p if p.exists() else None


def _table_profiles(
    datasource_specs: Sequence[Dict[str, Any]], *, sample_values: int,
    sample_cache: Optional[Dict[str, pd.DataFrame]] = None,
) -> List[Dict[str, Any]]:
    profiles: List[Dict[str, Any]] = []
    for spec in datasource_specs:
        name = _safe_name(str(spec.get("name") or spec.get("id") or "table"))
        if _is_image_spec(spec):
            image_path = _image_spec_path(spec)
            row: Dict[str, Any] = {
                "name": name,
                "type": "image",
                "path": image_path,
                "note": (
                    "Image datasource: not SQL-queryable directly. "
                    "Call extract_image_table to convert it into a markdown table, "
                    "or describe_image for a content summary."
                ),
            }
            if image_path and _safe_path(image_path) is not None:
                row["exists"] = True
                row["extension"] = Path(image_path).suffix.lower()
            else:
                row["exists"] = False
            profiles.append(row)
            continue
        try:
            table_frames = load_native_tables([spec])
            table_name, df = next(iter(table_frames.items()))
            if sample_cache is not None:
                sample_cache[str(table_name or name)] = df.iloc[:128].copy()
            row = {
                "name": str(table_name or name),
                "type": spec.get("type"),
                "rows": int(len(df)),
                "columns": _column_profile(df, sample_values=sample_values),
            }
            hints = _semantic_hints(spec)
            if hints:
                row["semantic_column_hints"] = hints
            profiles.append(row)
        except Exception as exc:
            profiles.append({"name": name, "type": spec.get("type"), "error": str(exc)})
    return profiles


def _tokens(text: str) -> set[str]:
    return {x.lower() for x in re.findall(r"[A-Za-z0-9_]+", text or "") if len(x) > 1}


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(text or "").lower()).strip()


def _dtype_kind(dtype: str, samples: Sequence[str]) -> str:
    dtype_l = str(dtype or "").lower()
    sample_text = " ".join(map(str, samples[:5])).lower()
    if "date" in dtype_l or re.search(r"\b\d{4}[-/]\d{1,2}[-/]\d{1,2}\b", sample_text):
        return "date"
    if any(x in dtype_l for x in ("int", "float", "double", "decimal")):
        return "numeric"
    if re.search(r"\b\d+(\.\d+)?\b", sample_text) and any(x in sample_text for x in ("$", "%", ".")):
        return "numeric"
    if any(x in sample_text for x in ("yes", "no", "true", "false")):
        return "boolean_or_category"
    return "text_or_category"


def _meaning_tokens(text: str) -> set[str]:
    base = _tokens(text.replace("_", " "))
    aliases = {
        "id": {"id", "identifier", "key", "code"},
        "name": {"name", "title", "label"},
        "date": {"date", "time", "year", "month", "day"},
        "amount": {"amount", "price", "cost", "total", "sum", "value", "sales", "revenue"},
        "count": {"count", "number", "qty", "quantity", "num"},
        "location": {"location", "address", "place", "site", "airport", "city", "country", "nation"},
        "country": {"country", "nation"},
        "city": {"city", "town"},
        "status": {"status", "state", "type", "category"},
        "aircraft": {"aircraft", "plane", "airplane", "flight", "model", "fleet"},
        "bedroom": {"bedroom", "bedrooms", "bed", "beds", "room", "rooms"},
        "bathroom": {"bathroom", "bathrooms", "bath", "baths"},
        "apartment": {"apartment", "apartments", "apt", "unit", "units"},
        "building": {"building", "buildings", "house", "address"},
        "facility": {"facility", "facilities", "amenity", "amenities"},
    }
    expanded = set(base)
    for token in list(base):
        for group in aliases.values():
            if token in group:
                expanded.update(group)
    return expanded


def _dirty_name_score(name: str) -> int:
    value = str(name or "")
    score = 0
    if re.fullmatch(r"k\d+", value, re.IGNORECASE):
        score += 3
    if re.fullmatch(r"(col|field|extra)_?\d+", value, re.IGNORECASE):
        score += 3
    if re.search(r"\bid\b|_id$", value, re.IGNORECASE):
        score += 1
    return score


def _is_key_like(name: str) -> bool:
    value = str(name or "")
    return bool(re.fullmatch(r"k\d+", value, re.IGNORECASE) or re.search(r"\bid\b|_id$|key|code", value, re.IGNORECASE))


def _sql_identifiers(sql: str) -> List[str]:
    found: List[str] = []
    for match in re.finditer(r"\b([A-Za-z_][\w]*)\.([A-Za-z_][\w]*)\b", sql or ""):
        found.append(match.group(2))
    for keyword in ("WHERE", "ORDER BY", "GROUP BY", "JOIN", "ON"):
        pattern = rf"{keyword}\s+(.+?)(?=\bWHERE\b|\bGROUP BY\b|\bORDER BY\b|\bLIMIT\b|\bJOIN\b|$)"
        for match in re.finditer(pattern, sql or "", flags=re.IGNORECASE | re.DOTALL):
            segment = match.group(1)
            for token in re.findall(r"\b[A-Za-z_][\w]*\b", segment):
                if token.upper() not in {
                    "AND",
                    "OR",
                    "NOT",
                    "NULL",
                    "IS",
                    "IN",
                    "LIKE",
                    "COUNT",
                    "SUM",
                    "AVG",
                    "MIN",
                    "MAX",
                    "ASC",
                    "DESC",
                    "SELECT",
                    "FROM",
                    "AS",
                    "ON",
                }:
                    found.append(token)
    return found


def _sql_aliases(sql: str) -> set[str]:
    aliases = {m.group(1).strip().lower() for m in re.finditer(r"\bAS\s+([A-Za-z_][\w]*)", sql or "", re.IGNORECASE)}
    select_match = re.search(r"\bSELECT\b(.+?)\bFROM\b", sql or "", re.IGNORECASE | re.DOTALL)
    if not select_match:
        return aliases
    select_text = select_match.group(1)
    for item in select_text.split(","):
        clean = item.strip()
        if not clean:
            continue
        tail = re.split(r"\s+", clean)[-1]
        if re.fullmatch(r"[A-Za-z_][\w]*", tail) and "." not in tail and "(" not in tail:
            aliases.add(tail.lower())
    return aliases


def _required_alias_renames(columns: Sequence[str], required_columns: Sequence[str]) -> Dict[str, str]:
    if len(columns) != len(required_columns):
        return {}
    required_by_lower = {str(column).strip().lower(): str(column) for column in required_columns}
    present = {str(column).strip().lower() for column in columns}
    missing = {
        lower: canonical
        for lower, canonical in required_by_lower.items()
        if lower not in present
    }
    renames: Dict[str, str] = {}
    used_required: set[str] = set()
    for column in columns:
        column_text = str(column)
        column_lower = column_text.strip().lower()
        if column_lower in required_by_lower:
            continue
        candidates = [
            (lower, canonical)
            for lower, canonical in missing.items()
            if lower not in used_required
            and (
                _meaning_tokens(column_text) & _meaning_tokens(canonical)
                or _norm(canonical) in _norm(column_text)
            )
        ]
        if len(candidates) == 1:
            lower, canonical = candidates[0]
            renames[column_text] = canonical
            used_required.add(lower)
    return renames


def _select_alias_columns(sql: str) -> Dict[str, str]:
    mapping: Dict[str, str] = {}
    select_match = re.search(r"\bSELECT\b(.+?)\bFROM\b", sql or "", re.IGNORECASE | re.DOTALL)
    if not select_match:
        return mapping
    for item in select_match.group(1).split(","):
        clean = item.strip()
        match = re.search(
            r"([A-Za-z_][\w]*(?:\.[A-Za-z_][\w]*)?)\s+AS\s+([A-Za-z_][\w]*)\b",
            clean,
            re.IGNORECASE,
        )
        if not match:
            continue
        expr = match.group(1)
        alias = match.group(2).lower()
        mapping[alias] = expr.split(".")[-1]
    return mapping


def _sql_join_pairs(sql: str) -> List[tuple[str, str]]:
    pairs: List[tuple[str, str]] = []
    for left, right in re.findall(
        r"\bON\b\s+([A-Za-z_][\w]*\.[A-Za-z_][\w]*)\s*=\s*([A-Za-z_][\w]*\.[A-Za-z_][\w]*)",
        sql or "",
        flags=re.IGNORECASE,
    ):
        pairs.append((left.split(".")[-1], right.split(".")[-1]))
    return pairs


def _known_columns(table_profiles: Sequence[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    columns: Dict[str, Dict[str, Any]] = {}
    for table in table_profiles:
        for col in table.get("columns") or []:
            if not isinstance(col, dict):
                continue
            name = str(col.get("name") or "")
            if name:
                columns[name.lower()] = {
                    **col,
                    "table": str(table.get("name") or ""),
                    "rows": table.get("rows"),
                }
    return columns


def _candidate_columns(candidates: Sequence[Dict[str, Any]], *, min_confidence: float = 0.75) -> set[str]:
    selected: set[str] = set()
    for row in candidates:
        try:
            confidence = float(row.get("confidence") or 0)
        except Exception:
            confidence = 0.0
        if confidence >= min_confidence:
            column = str(row.get("physical_column") or "")
            if column:
                selected.add(column.lower())
    return selected


def _extract_predicate_requirements(question: str) -> List[Dict[str, Any]]:
    q = str(question or "")
    q_lower = q.lower()
    requirements: List[Dict[str, Any]] = []
    comparison_patterns = [
        (r"(?:more than|greater than|over|above)\s+(\d+(?:\.\d+)?)\s+([a-zA-Z_ ]{0,35})", ">"),
        (r"(?:at least|no less than)\s+(\d+(?:\.\d+)?)\s+([a-zA-Z_ ]{0,35})", ">="),
        (r"(?:less than|fewer than|under|below)\s+(\d+(?:\.\d+)?)\s+([a-zA-Z_ ]{0,35})", "<"),
        (r"(?:at most|no more than)\s+(\d+(?:\.\d+)?)\s+([a-zA-Z_ ]{0,35})", "<="),
        (r"(?:exactly|equal to|equals?)\s+(\d+(?:\.\d+)?)\s+([a-zA-Z_ ]{0,35})", "="),
        (r"([a-zA-Z_ ]{0,35})\s*(?:>|>=|<|<=|=)\s*(\d+(?:\.\d+)?)", ""),
    ]
    for pattern, default_op in comparison_patterns:
        for match in re.finditer(pattern, q_lower):
            groups = match.groups()
            if default_op:
                value = groups[0]
                phrase = groups[1].strip()
                operator = default_op
            else:
                phrase = groups[0].strip()
                value = groups[1]
                operator_match = re.search(r"(>=|<=|>|<|=)", match.group(0))
                operator = operator_match.group(1) if operator_match else "="
            if not phrase:
                window_start = max(0, match.start() - 45)
                phrase = q_lower[window_start : match.start()].strip()
            tokens = sorted(_meaning_tokens(phrase))[:12]
            if not tokens:
                tokens = sorted(_meaning_tokens(q_lower))[:12]
            requirements.append(
                {
                    "kind": "comparison",
                    "phrase": phrase or match.group(0),
                    "operator": operator,
                    "value": value,
                    "target_tokens": tokens,
                    "evidence": match.group(0),
                }
            )
    keyword_groups = {
        "bedroom": {"bedroom", "bedrooms", "bed", "beds"},
        "bathroom": {"bathroom", "bathrooms", "bath", "baths"},
        "room": {"room", "rooms"},
        "facility": {"facility", "facilities", "amenity", "amenities"},
        "building": {"building", "buildings", "address"},
        "aircraft": {"aircraft", "plane", "airplane", "flight"},
    }
    seen = {str(req.get("phrase")) + str(req.get("value")) for req in requirements}
    filter_context = bool(requirements) or any(
        cue in q_lower for cue in (" with ", " where ", " having ", " have ", " has ", " whose ", " without ")
    )
    if filter_context:
        for label, words in keyword_groups.items():
            if words & _tokens(q_lower):
                key = label + "_keyword"
                if key in seen:
                    continue
                requirements.append(
                    {
                        "kind": "keyword",
                        "phrase": label,
                        "operator": "",
                        "value": "",
                        "target_tokens": sorted(_meaning_tokens(label)),
                        "evidence": "question_keyword",
                    }
                )
    if any(word in q_lower for word in ("distinct", "unique", "different")):
        requirements.append(
            {
                "kind": "distinct",
                "phrase": "distinct/unique",
                "operator": "",
                "value": "",
                "target_tokens": [],
                "evidence": "question_distinct",
            }
        )
    if any(word in q_lower for word in ("top", "highest", "lowest", "first", "last", "most", "least")):
        requirements.append(
            {
                "kind": "ordering",
                "phrase": "order-sensitive",
                "operator": "",
                "value": "",
                "target_tokens": sorted(_meaning_tokens(q_lower))[:12],
                "evidence": "question_ordering",
            }
        )
    return requirements[:12]


def _score_column_for_requirement(
    column: str,
    dtype: str,
    samples: Sequence[str],
    requirement: Dict[str, Any],
) -> Dict[str, Any]:
    req_tokens = set(map(str, requirement.get("target_tokens") or []))
    column_tokens = _meaning_tokens(str(column))
    sample_tokens = _meaning_tokens(" ".join(map(str, samples[:5])))
    dtype_kind = _dtype_kind(dtype, samples)
    score = 0.0
    evidence: List[str] = []
    overlap = req_tokens & column_tokens
    if overlap:
        score += 0.45 + 0.08 * len(overlap)
        evidence.append("column_overlap=" + ",".join(sorted(overlap)[:6]))
    sample_overlap = req_tokens & sample_tokens
    if sample_overlap:
        score += 0.12
        evidence.append("sample_overlap=" + ",".join(sorted(sample_overlap)[:6]))
    phrase_norm = _norm(str(requirement.get("phrase") or ""))
    col_norm = _norm(str(column))
    if phrase_norm and (phrase_norm in col_norm or col_norm in phrase_norm):
        score += 0.25
        evidence.append("normalized_substring")
    if requirement.get("kind") == "comparison" and dtype_kind == "numeric":
        score += 0.25
        evidence.append("numeric_predicate_dtype")
    if req_tokens & {"bedroom", "bedrooms", "bed", "beds", "room", "rooms"} and any(
        token in column_tokens for token in ("bedroom", "bedrooms", "bed", "beds", "room", "rooms")
    ):
        score += 0.35
        evidence.append("room_count_semantics")
    if req_tokens & {"bathroom", "bathrooms", "bath", "baths"} and any(
        token in column_tokens for token in ("bathroom", "bathrooms", "bath", "baths")
    ):
        score += 0.35
        evidence.append("bathroom_semantics")
    if req_tokens & {"facility", "facilities", "amenity", "amenities"} and any(
        token in column_tokens for token in ("facility", "facilities", "amenity", "amenities")
    ):
        score += 0.25
        evidence.append("facility_semantics")
    confidence = round(max(0.0, min(1.0, score)), 3)
    risk = "low" if confidence >= 0.75 else ("medium" if confidence >= 0.45 else "high")
    return {
        "confidence": confidence,
        "evidence": evidence[:8],
        "risk": risk,
        "dtype_kind": dtype_kind,
    }


def _predicate_candidates(
    datasource_specs: Sequence[Dict[str, Any]],
    *,
    question: str,
    sample_values: int,
) -> List[Dict[str, Any]]:
    requirements = [
        req for req in _extract_predicate_requirements(question) if req.get("kind") in {"comparison", "keyword"}
    ]
    rows: List[Dict[str, Any]] = []
    for req in requirements:
        for spec in datasource_specs:
            source_name = str(spec.get("name") or spec.get("id") or "")
            try:
                table_frames = load_native_tables([spec])
            except Exception:
                continue
            for table_name, df in table_frames.items():
                for column in df.columns:
                    series = df[column]
                    samples = representative_values(series, max(1, sample_values))
                    scored = _score_column_for_requirement(str(column), str(series.dtype), samples, req)
                    if float(scored["confidence"]) < 0.4:
                        continue
                    rows.append(
                        {
                            "requirement": req,
                            "source": source_name or str(table_name),
                            "table": str(table_name),
                            "physical_column": str(column),
                            "operator": req.get("operator") or "",
                            "value": req.get("value") or "",
                            "dtype": str(series.dtype),
                            "sample_values": samples[:sample_values],
                            **scored,
                        }
                    )
    rows.sort(key=lambda item: float(item.get("confidence") or 0), reverse=True)
    return rows[:30]


def _coverage_summary(
    datasource_specs: Sequence[Dict[str, Any]],
    *,
    output_candidates: Sequence[Dict[str, Any]],
    predicate_candidates: Sequence[Dict[str, Any]],
    join_candidates_by_source: Optional[Dict[str, int]] = None,
) -> Dict[str, Any]:
    selected_sources = {str(spec.get("name") or spec.get("id") or "") for spec in datasource_specs}
    output_sources = {
        str(row.get("source"))
        for row in output_candidates
        if float(row.get("confidence") or 0) >= 0.75
    }
    predicate_sources = {
        str(row.get("source"))
        for row in predicate_candidates
        if float(row.get("confidence") or 0) >= 0.75
    }
    join_sources = set(join_candidates_by_source or {})
    missing: List[str] = []
    if not output_sources:
        missing.append("required_output_columns")
    if predicate_candidates and not predicate_sources:
        missing.append("predicate_columns")
    if len(selected_sources) > 1 and not join_sources:
        missing.append("join_evidence")
    return {
        "datasource_count": len(datasource_specs),
        "covered_output_sources": sorted(output_sources),
        "covered_predicate_sources": sorted(predicate_sources),
        "join_sources": sorted(join_sources),
        "missing": missing,
        "risk": "high" if missing else "low",
    }


def _column_semantic_candidates(
    datasource_specs: Sequence[Dict[str, Any]],
    *,
    question: str,
    required_columns: Sequence[str],
    sample_values: int,
) -> List[Dict[str, Any]]:
    query_tokens = _meaning_tokens(question)
    required = [str(col) for col in required_columns or []]
    rows: List[Dict[str, Any]] = []
    for spec in datasource_specs:
        source_name = str(spec.get("name") or spec.get("id") or "")
        try:
            table_frames = load_native_tables([spec])
        except Exception:
            continue
        for table_name, df in table_frames.items():
            for column in df.columns:
                series = df[column]
                samples = representative_values(series, max(1, sample_values))
                column_tokens = _meaning_tokens(str(column))
                dtype_kind = _dtype_kind(str(series.dtype), samples)
                sample_tokens = _meaning_tokens(" ".join(samples))
                best_required = ""
                best_req_score = 0.0
                best_req_evidence: List[str] = []
                for req in required:
                    req_tokens = _meaning_tokens(req)
                    score = 0.0
                    evidence: List[str] = []
                    overlap = req_tokens & column_tokens
                    if overlap:
                        score += 0.45 + 0.08 * len(overlap)
                        evidence.append("required_name_overlap=" + ",".join(sorted(overlap)))
                    sample_overlap = req_tokens & sample_tokens
                    if sample_overlap:
                        score += 0.15
                        evidence.append("sample_overlap=" + ",".join(sorted(sample_overlap)))
                    req_norm = _norm(req)
                    col_norm = _norm(str(column))
                    if req_norm and (req_norm in col_norm or col_norm in req_norm):
                        score += 0.3
                        evidence.append("normalized_substring")
                    if ("date" in req_tokens or "time" in req_tokens) and dtype_kind == "date":
                        score += 0.2
                        evidence.append("date_dtype_or_sample")
                    if req_tokens & {"amount", "price", "cost", "total", "sum", "value", "sales", "revenue", "count", "qty", "quantity", "number"} and dtype_kind == "numeric":
                        score += 0.15
                        evidence.append("numeric_dtype")
                    if req_tokens & {"location", "address", "place", "site", "airport", "city", "country", "nation"}:
                        location_like = any(
                            re.search(r"[A-Za-z][^,]{0,40},\s*[A-Za-z]", sample)
                            for sample in samples[:3]
                        )
                        if location_like:
                            score += 0.12
                            evidence.append("location_like_samples")
                        if "location" in _tokens(req) and location_like and _dirty_name_score(str(column)) >= 2:
                            score += 0.65
                            evidence.append("dirty_location_like_samples")
                        narrow_geo = {"country", "nation", "city", "town"} & column_tokens
                        if "location" in _tokens(req) and narrow_geo and not (_tokens(question) & narrow_geo):
                            score -= 0.35
                            evidence.append("generic_location_penalized_narrow_geo_column")
                    if req_tokens & {"aircraft", "plane", "airplane", "flight", "model", "fleet"}:
                        if any(re.search(r"[A-Za-z].*\d|\d.*[A-Za-z]", sample) for sample in samples[:5]):
                            score += 0.12
                            evidence.append("model_like_samples")
                            if _dirty_name_score(str(column)) >= 2:
                                score += 0.65
                                evidence.append("dirty_model_like_samples")
                    if _is_key_like(str(column)) and not (req_tokens & {"id", "identifier", "key", "code"}):
                        score -= 0.45
                        evidence.append("identifier_column_for_non_identifier_output")
                    if (
                        dtype_kind == "numeric"
                        and req_tokens & {"aircraft", "plane", "airplane", "model", "fleet"}
                        and "name" in query_tokens
                    ):
                        score -= 0.55
                        evidence.append("numeric_candidate_for_named_entity")
                    if score > best_req_score:
                        best_required = req
                        best_req_score = score
                        best_req_evidence = evidence
                question_overlap = query_tokens & (column_tokens | sample_tokens)
                if question_overlap:
                    best_req_score += min(0.2, 0.04 * len(question_overlap))
                    best_req_evidence.append("question_overlap=" + ",".join(sorted(question_overlap)[:6]))
                if any("generic_location_penalized_narrow_geo_column" in item for item in best_req_evidence):
                    best_req_score = min(best_req_score, 0.55)
                if any("identifier_column_for_non_identifier_output" in item for item in best_req_evidence):
                    best_req_score = min(best_req_score, 0.55)
                if any("numeric_candidate_for_named_entity" in item for item in best_req_evidence):
                    best_req_score = min(best_req_score, 0.55)
                confidence = round(max(0.0, min(1.0, best_req_score)), 3)
                if confidence >= 0.75:
                    risk = "low"
                elif confidence >= 0.45:
                    risk = "medium"
                else:
                    risk = "high"
                rows.append(
                    {
                        "source": source_name or str(table_name),
                        "table": str(table_name),
                        "required_column": best_required,
                        "physical_column": str(column),
                        "dtype": str(series.dtype),
                        "sample_values": samples[:sample_values],
                        "matched_required_column": best_required,
                        "likely_meaning": best_required or ", ".join(sorted(column_tokens)[:4]) or str(column),
                        "confidence": confidence,
                        "evidence": best_req_evidence[:6],
                        "risk": risk,
                        "dtype_kind": dtype_kind,
                    }
                )
    rows.sort(key=lambda item: (float(item.get("confidence") or 0), item.get("risk") == "low"), reverse=True)
    return rows


def infer_column_semantics(
    datasource_specs: Sequence[Dict[str, Any]],
    *,
    question: str,
    required_columns: Sequence[str],
    sample_values: int,
) -> List[Dict[str, Any]]:
    candidates = _column_semantic_candidates(
        datasource_specs,
        question=question,
        required_columns=required_columns,
        sample_values=sample_values,
    )
    required = [str(col) for col in required_columns or []]
    if not required:
        return [row for row in candidates if float(row.get("confidence") or 0) >= 0.8][:20]
    chosen: List[Dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for req in required:
        matched = [row for row in candidates if row.get("matched_required_column") == req]
        confident = [row for row in matched if float(row.get("confidence") or 0) >= 0.8]
        fallback = [row for row in matched if 0.6 <= float(row.get("confidence") or 0) < 0.8][:1]
        for row in [*confident[:4], *fallback]:
            key = (str(row.get("source")), str(row.get("table")), str(row.get("physical_column")))
            if key not in seen:
                if float(row.get("confidence") or 0) < 0.8:
                    row = {
                        **row,
                        "risk": "high",
                        "usage_note": "Low-confidence candidate; verify against sample values before using.",
                    }
                chosen.append(row)
                seen.add(key)
    for row in [row for row in candidates if float(row.get("confidence") or 0) >= 0.8]:
        if len(chosen) >= 40:
            break
        key = (str(row.get("source")), str(row.get("table")), str(row.get("physical_column")))
        if key not in seen:
            chosen.append(row)
            seen.add(key)
    return chosen


def _join_candidates_for_frames(frames: Dict[str, pd.DataFrame]) -> List[Dict[str, Any]]:
    candidates: List[Dict[str, Any]] = []
    names = list(frames.keys())
    for i, left_name in enumerate(names):
        left = frames[left_name]
        for right_name in names[i + 1 :]:
            right = frames[right_name]
            for left_col in left.columns:
                left_tokens = _meaning_tokens(str(left_col))
                for right_col in right.columns:
                    right_tokens = _meaning_tokens(str(right_col))
                    overlap = left_tokens & right_tokens
                    if str(left_col).lower() == str(right_col).lower() or overlap:
                        candidates.append(
                            {
                                "left": str(left_name),
                                "left_column": str(left_col),
                                "right": str(right_name),
                                "right_column": str(right_col),
                                "evidence": "name_overlap=" + ",".join(sorted(overlap)) if overlap else "exact_name",
                            }
                        )
    return candidates[:12]


def _sample_set(series: pd.Series, limit: int) -> set[str]:
    return {
        str(value).strip().lower()
        for value in series.dropna().astype(str).head(max(1, limit)).tolist()
        if str(value).strip()
    }


def _key_sample_set(series: pd.Series, limit: int) -> set[str]:
    """Return comparable signatures for key-like values without assuming a prefix."""
    signatures: set[str] = set()
    for value in series.dropna().astype(str).head(max(1, limit)).tolist():
        compact = re.sub(r"[^a-z0-9]+", "", str(value).strip().lower())
        if not compact:
            continue
        trailing_digits = re.search(r"(\d+)$", compact)
        if trailing_digits:
            digits = trailing_digits.group(1)
            signatures.add(f"numeric:{int(digits)}")
    return signatures


def _cross_datasource_join_candidates(
    loaded_frames: Dict[int, tuple[str, pd.DataFrame]],
    *,
    sample_values: int,
    dialect: str = 'duckdb',
    source_row_counts: Optional[Dict[int, int]] = None,
    candidate_limit: Optional[int] = 3,
) -> Dict[int, List[Dict[str, Any]]]:
    by_index: Dict[int, List[Dict[str, Any]]] = {idx: [] for idx in loaded_frames}
    items = list(loaded_frames.items())
    # Prompt example count is not an adequate profiling budget for a relation.
    sample_limit = 128
    profiles = {(idx, str(column)): sample_key_profile(frame[column], sample_limit)
                for idx, (_, frame) in items for column in frame.columns}
    if source_row_counts is not None:
        for (idx, _), profile in profiles.items():
            profile['complete'] = idx in source_row_counts and source_row_counts[idx] <= sample_limit
    profile_ids, unique_profiles, column_info = {}, [], {}
    for (idx, column), profile in profiles.items():
        signature = (frozenset(profile['raw'].items()), frozenset(profile['normalized'].items()),
                     profile['normalization_collision'], profile['mixed_prefixes'], profile['complete'])
        if signature not in profile_ids:
            profile_ids[signature] = len(unique_profiles)
            unique_profiles.append(profile)
        column_info[(idx, column)] = {
            'name': column.lower(), 'tokens': _tokens(column.replace('_', ' ')) - {'id', 'key', 'code'},
            'raw': frozenset(profile['raw']), 'normalized': frozenset(profile['normalized']),
            'normalization_safe': not (profile['normalization_collision'] or profile['mixed_prefixes']),
            'key_like': _is_key_like(column), 'profile_id': profile_ids[signature],
        }

    @lru_cache(maxsize=8192)
    def evidence_for(left_id, right_id, key_like):
        # Identical observed distributions share calculations, not semantic labels.
        return join_sample_evidence(unique_profiles[left_id], unique_profiles[right_id], key_like=key_like)

    for pos, (left_idx, (left_name, left_df)) in enumerate(items):
        for right_idx, (right_name, right_df) in items[pos + 1 :]:
            for left_col in left_df.columns:
                left_info = column_info[(left_idx, str(left_col))]
                left_profile = profiles[(left_idx, str(left_col))]
                left_values = left_info['raw']
                if not left_values:
                    continue
                for right_col in right_df.columns:
                    right_info = column_info[(right_idx, str(right_col))]
                    right_profile = profiles[(right_idx, str(right_col))]
                    right_values = right_info['raw']
                    if not right_values:
                        continue
                    name_overlap = left_info['tokens'] & right_info['tokens']
                    value_overlap = left_values & right_values
                    key_like = left_info['key_like'] and right_info['key_like']
                    normalized_key_overlap = (len(left_info['normalized'] & right_info['normalized'])
                        if key_like and left_info['normalization_safe'] and right_info['normalization_safe'] else 0)
                    exact_name = left_info['name'] == right_info['name']
                    if (
                        not exact_name
                        and not name_overlap
                        and len(value_overlap) < 2
                        and not normalized_key_overlap
                    ):
                        continue
                    stats = evidence_for(left_info['profile_id'], right_info['profile_id'], key_like)
                    evidence: List[str] = []
                    if exact_name:
                        evidence.append("exact_column_name")
                    if name_overlap:
                        evidence.append("column_token_overlap=" + ",".join(sorted(name_overlap)[:5]))
                    if value_overlap:
                        evidence.append(f"value_overlap={len(value_overlap)}")
                    if normalized_key_overlap:
                        evidence.append(f"normalized_key_overlap={normalized_key_overlap}")
                    confidence = 0.15
                    if exact_name:
                        confidence += 0.3
                    if name_overlap:
                        confidence += min(0.15, 0.05 * len(name_overlap))
                    if value_overlap:
                        confidence += min(
                            0.4,
                            len(value_overlap) / max(3, min(len(left_values), len(right_values))),
                        )
                    if normalized_key_overlap and not value_overlap:
                        confidence += min(
                            0.5,
                            normalized_key_overlap
                            / max(2, min(len(left_profile['normalized']), len(right_profile['normalized']))),
                        )
                    if not value_overlap and not normalized_key_overlap:
                        confidence = min(confidence, 0.45)
                    if key_like:
                        confidence += join_structure_bonus(stats['coverage'])
                    if stats['coverage']['comparison'] == 'normalized_candidate':
                        confidence = min(confidence, 0.75)
                    row = {
                        "left_index": left_idx,
                        "left": left_name,
                        "left_column": str(left_col),
                        "right_index": right_idx,
                        "right": right_name,
                        "right_column": str(right_col),
                        "confidence": round(min(1.0, confidence), 3),
                        "evidence": evidence,
                        "coverage": dict(stats['coverage']),
                    }
                    if normalized_key_overlap and not value_overlap:
                        row["requires_normalization"] = True
                        left_sql = normalized_key_expression(left_name, str(left_col), left_profile, dialect=dialect)
                        right_sql = normalized_key_expression(right_name, str(right_col), right_profile, dialect=dialect)
                        if left_sql and right_sql:
                            row['normalization_sql'] = {'left': left_sql, 'right': right_sql,
                                'scope': 'Sample-supported format equality; entity identity is unverified.'}
                        row["normalization_hint"] = (
                            "Raw keys differ; numeric-component alignment is only a candidate. "
                            "Verify entity identity and collisions before removing prefixes/zeros."
                        )
                    by_index[left_idx].append(row)
                    by_index[right_idx].append(row)
    for idx, candidates in by_index.items():
        def support_group(row):
            return (row['left_index'], row['right_index'], row['confidence'], tuple(row['coverage'].items()))
        support_counts = Counter(support_group(row) for row in candidates)
        for row in candidates:
            prior = join_name_prior(row['left'], row['left_column'], row['right'], row['right_column'],
                left_unique=row['coverage']['left_unique'], right_unique=row['coverage']['right_unique'],
                has_alternative=support_counts[support_group(row)] > 1)
            if prior:
                row['name_role_prior'] = prior
                row['name_role_evidence'] = (
                    'Identifier name refers to the other entity, whose sampled key is unique; verify the relationship.'
                    if prior > 0 else
                    'Named as its own record identifier; another key matches this related table equally well. Verify the foreign-key role.')
        groups = defaultdict(list)
        for row in candidates:
            groups[(row['left_index'], row['right_index'])].append(row)
        candidates = [row for group in groups.values() for row in sorted(group, key=lambda item: (
            float(item.get('confidence') or 0), min(item['coverage']['left'], item['coverage']['right']),
            int(item.get('name_role_prior') or 0)), reverse=True)]
        candidates.sort(key=lambda item: (float(item.get('confidence') or 0),
            min(item['coverage']['left'], item['coverage']['right'])), reverse=True)
        if candidate_limit is None:
            by_index[idx] = candidates
            continue
        selected = candidates[:max(0, candidate_limit)]
        normalized = next((row for row in candidates if row.get('normalization_sql')), None)
        if candidate_limit and normalized and normalized not in selected:
            selected = [*selected[:max(0, candidate_limit - 1)], normalized]
        by_index[idx] = selected
    return by_index


def rank_datasources(
    datasource_specs: Sequence[Dict[str, Any]],
    *,
    question: str,
    required_columns: Sequence[str],
    sample_values: int,
) -> List[Dict[str, Any]]:
    query_tokens = _tokens(question + " " + " ".join(map(str, required_columns)))
    semantic_candidates = infer_column_semantics(
        datasource_specs,
        question=question,
        required_columns=required_columns,
        sample_values=sample_values,
    )
    semantic_by_source: Dict[str, List[Dict[str, Any]]] = {}
    for candidate in semantic_candidates:
        if float(candidate.get("confidence") or 0) < 0.7:
            continue
        semantic_by_source.setdefault(str(candidate.get("source") or ""), []).append(candidate)
    predicate_requirements = [
        req for req in _extract_predicate_requirements(question) if req.get("kind") in {"comparison", "keyword"}
    ]
    scores: List[Dict[str, Any]] = []
    loaded_frames: Dict[int, tuple[str, pd.DataFrame]] = {}
    for idx, spec in enumerate(datasource_specs):
        name = str(spec.get("name") or spec.get("id") or "")
        score = 0.0
        reasons: List[str] = []
        risks: List[str] = []
        join_candidates: List[Dict[str, Any]] = []
        name_hits = len(_tokens(name) & query_tokens)
        if name_hits:
            score += name_hits * 4.0
            reasons.append(f"name_hits={name_hits}")
        try:
            table_frames = load_native_tables([spec])
            _table_name, df = next(iter(table_frames.items()))
            loaded_frames[idx] = (str(_table_name or name), df)
            column_hits = 0
            sample_hits = 0
            dtype_hits = 0
            predicate_hits = 0
            id_like_cols = 0
            for column in df.columns:
                col_tokens = _tokens(str(column))
                column_hits += len(col_tokens & query_tokens)
                if col_tokens & {"id", "key", "code"} or str(column).lower().endswith("_id"):
                    id_like_cols += 1
                samples = df[column].dropna().astype(str).head(sample_values).tolist()
                dtype_kind = _dtype_kind(str(df[column].dtype), samples)
                if dtype_kind == "date" and query_tokens & {"date", "time", "year", "month", "day"}:
                    dtype_hits += 1
                if dtype_kind == "numeric" and query_tokens & {"amount", "total", "sum", "count", "price", "cost", "value"}:
                    dtype_hits += 1
                for req in predicate_requirements:
                    scored = _score_column_for_requirement(str(column), str(df[column].dtype), samples, req)
                    if float(scored.get("confidence") or 0) >= 0.75:
                        predicate_hits += 1
                for value in df[column].dropna().astype(str).head(sample_values).tolist():
                    if _tokens(value) & query_tokens:
                        sample_hits += 1
            if column_hits:
                score += column_hits * 3.0
                reasons.append(f"column_hits={column_hits}")
            if sample_hits:
                score += min(sample_hits, 8)
                reasons.append(f"sample_hits={sample_hits}")
            if dtype_hits:
                score += dtype_hits * 1.5
                reasons.append(f"dtype_hits={dtype_hits}")
            if predicate_hits:
                score += predicate_hits * 4.0
                reasons.append(f"predicate_hits={predicate_hits}")
            if required_columns:
                required_hits: List[str] = []
                for col in required_columns:
                    req_norm = _norm(str(col))
                    req_tokens = _meaning_tokens(str(col))
                    for physical_column in df.columns:
                        physical_norm = _norm(str(physical_column))
                        if not (req_norm == physical_norm or (req_norm and req_norm in physical_norm)):
                            continue
                        samples = df[physical_column].dropna().astype(str).head(sample_values).tolist()
                        if (
                            "name" in _tokens(question)
                            and req_tokens & {"aircraft", "plane", "airplane", "model", "fleet"}
                            and _dtype_kind(str(df[physical_column].dtype), samples) == "numeric"
                        ):
                            continue
                        required_hits.append(str(col))
                        break
                semantic_hits = {
                    str(candidate.get("matched_required_column") or "")
                    for candidate in semantic_by_source.get(name, [])
                    if candidate.get("matched_required_column")
                }
                semantic_hits &= {str(col) for col in required_columns}
                all_required_hits = sorted(set(required_hits) | semantic_hits)
                if required_hits:
                    score += len(required_hits) * 5.0
                    reasons.append(f"required_hits={len(required_hits)}")
                semantic_only_hits = semantic_hits - set(required_hits)
                if semantic_only_hits:
                    score += len(semantic_only_hits) * 4.0
                    reasons.append(f"semantic_required_hits={len(semantic_only_hits)}")
            else:
                all_required_hits = []
            row_count = int(len(df))
            if row_count == 0:
                risks.append("empty_table")
                score -= 5
            elif row_count < 3:
                risks.append("very_small_table")
            if id_like_cols:
                reasons.append(f"id_like_columns={id_like_cols}")
            role = "fact" if row_count >= 20 and len(df.columns) >= 3 else "lookup"
            if column_hits == 0 and sample_hits == 0 and name_hits == 0:
                role = "distractor"
                risks.append("no_question_overlap")
            if id_like_cols and row_count < 2000:
                role = "dimension" if role != "distractor" else role
        except Exception as exc:
            reasons.append(f"inspect_error={str(exc)[:80]}")
            role = "unknown"
            risks.append("inspect_error")
        scores.append(
            {
                "index": idx,
                "name": name,
                "score": round(score, 3),
                "likely_role": role,
                "selected_reason": reasons[:8],
                "excluded_reason": risks[:6],
                "join_candidates": join_candidates,
                "covered_required_columns": all_required_hits,
                "risk": "high" if risks else ("medium" if score <= 0 else "low"),
                "reasons": reasons,
            }
        )
    cross_join_candidates = _cross_datasource_join_candidates(
        loaded_frames,
        sample_values=sample_values,
        dialect=sql_dialect_for_datasources(datasource_specs),
    )
    dependencies = named_query_dependencies(question, {
        idx: {'table': name, 'columns': list(frame.columns)} for idx, (name, frame) in loaded_frames.items()
    }, required_columns)
    for row in scores:
        idx = int(row.get("index") or 0)
        row['query_dependencies'] = [dependency['label'] for dependency in dependencies if idx in dependency['providers']]
        candidates = cross_join_candidates.get(idx, [])
        if candidates:
            row["join_candidates"] = candidates
            row["score"] = round(float(row.get("score") or 0) + min(4.0, len(candidates) * 0.75), 3)
            row.setdefault("selected_reason", []).append(f"join_candidates={len(candidates)}")
            if row.get("likely_role") == "distractor":
                row["likely_role"] = "join_candidate"
                row["risk"] = "medium"
        row["coverage_summary"] = {
            "has_required_column_hint": any(
                str(reason).startswith("required_hits=") for reason in row.get("selected_reason", [])
            ),
            "has_predicate_hint": any(
                str(reason).startswith("predicate_hits=") for reason in row.get("selected_reason", [])
            ),
            "has_join_hint": bool(candidates),
            "risk": row.get("risk", "medium"),
        }
    return sorted(scores, key=lambda item: item["score"], reverse=True)


def datasource_set_plan(
    datasource_specs: Sequence[Dict[str, Any]],
    *,
    question: str,
    required_columns: Sequence[str],
    sample_values: int,
    top_k: int = 2,
    _ranked: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    ranked = _ranked if _ranked is not None else rank_datasources(
        datasource_specs,
        question=question,
        required_columns=required_columns,
        sample_values=sample_values,
    )
    pool = ranked[: min(8, len(ranked))]
    requested = {str(col) for col in required_columns or []}
    requested_dependencies = {label for item in ranked for label in item.get('query_dependencies', [])}

    def evaluate_set(items: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
        indices = {int(item.get("index") or 0) for item in items}
        covered = {
            str(column)
            for item in items
            for column in (item.get("covered_required_columns") or [])
        } & requested
        covered_dependencies = {label for item in items for label in item.get('query_dependencies', [])}
        missing_dependencies = requested_dependencies - covered_dependencies
        join_candidates: List[Dict[str, Any]] = []
        seen_joins: set[tuple[int, str, int, str]] = set()
        for item in items:
            for candidate in item.get("join_candidates") or []:
                left_idx = int(candidate.get("left_index") or 0)
                right_idx = int(candidate.get("right_index") or 0)
                if left_idx not in indices or right_idx not in indices:
                    continue
                key = (
                    left_idx,
                    str(candidate.get("left_column") or ""),
                    right_idx,
                    str(candidate.get("right_column") or ""),
                )
                if key not in seen_joins:
                    join_candidates.append(candidate)
                    seen_joins.add(key)

        strong_joins = [row for row in join_candidates if float(row.get("confidence") or 0) >= 0.65]
        connected = len(items) <= 1
        if len(items) > 1 and strong_joins:
            graph = {idx: set() for idx in indices}
            for row in strong_joins:
                left_idx = int(row.get("left_index") or 0)
                right_idx = int(row.get("right_index") or 0)
                graph[left_idx].add(right_idx)
                graph[right_idx].add(left_idx)
            seen = set()
            pending = [next(iter(indices))]
            while pending:
                current = pending.pop()
                if current in seen:
                    continue
                seen.add(current)
                pending.extend(graph[current] - seen)
            connected = seen == indices

        missing = sorted(requested - covered)
        minimum_cover_size = len(items)
        if (requested or requested_dependencies) and not missing and not missing_dependencies:
            for size in range(1, len(items) + 1):
                if any(
                    requested <= {
                        str(column)
                        for item in subset
                        for column in (item.get("covered_required_columns") or [])
                    } and requested_dependencies <= {label for item in subset for label in item.get('query_dependencies', [])}
                    for subset in itertools.combinations(items, size)
                ):
                    minimum_cover_size = size
                    break
        redundant_sources = max(0, len(items) - minimum_cover_size)
        bridge_sources: set[int] = set()
        for item in items:
            item_index = int(item.get("index") or 0)
            if item.get("covered_required_columns"):
                continue
            connected_peers = {
                int(row.get("right_index") or 0)
                if int(row.get("left_index") or 0) == item_index
                else int(row.get("left_index") or 0)
                for row in strong_joins
                if item_index
                in {int(row.get("left_index") or 0), int(row.get("right_index") or 0)}
            }
            if len(connected_peers) >= 2:
                bridge_sources.add(item_index)
        penalized_redundant_sources = max(0, redundant_sources - len(bridge_sources))
        predicate_covered = any(
            "predicate_hits=" in str(reason)
            for item in items
            for reason in (item.get("selected_reason") or [])
        )
        mean_relevance = sum(min(12.0, float(item.get("score") or 0)) for item in items) / max(1, len(items))
        strongest_join = max((float(row.get("confidence") or 0) for row in strong_joins), default=0.0)
        set_score = (
            len(covered) * 20.0
            - len(missing) * 15.0
            + len(covered_dependencies) * 12.0 - len(missing_dependencies) * 15.0
            + mean_relevance
            + strongest_join * 15.0
            + (5.0 if connected and len(items) > 1 else 0.0)
            + (4.0 if predicate_covered else 0.0)
            - max(0, len(items) - 1) * 2.0
            - penalized_redundant_sources * 8.0
            + len(bridge_sources) * 8.0
        )
        if len(items) > 1 and not connected:
            set_score -= 25.0
        return {
            "items": list(items),
            "score": round(set_score, 3),
            "covered": sorted(covered),
            "missing": missing,
            "covered_dependencies": sorted(covered_dependencies),
            "missing_dependencies": sorted(missing_dependencies),
            "predicate_covered": predicate_covered,
            "join_candidates": sorted(
                join_candidates,
                key=lambda row: float(row.get("confidence") or 0),
                reverse=True,
            ),
            "connected": connected,
            "redundant_sources": redundant_sources,
            "bridge_sources": sorted(bridge_sources),
        }

    candidates = [
        evaluate_set(combo)
        for size in range(1, min(max(1, top_k), len(pool)) + 1)
        for combo in itertools.combinations(pool, size)
    ]
    candidates.sort(key=lambda item: float(item.get("score") or 0), reverse=True)
    best = candidates[0] if candidates else evaluate_set(ranked[:1])
    selected = best["items"]
    covered_requirements = best["covered"]
    missing_requirements = best["missing"]
    join_candidates = best["join_candidates"]
    predicate_covered = bool(best["predicate_covered"])
    risk = "low" if selected else "high"
    if selected and (missing_requirements or best['missing_dependencies']):
        risk = "medium"
    if len(selected) > 1 and not best["connected"]:
        risk = "high"
    return {
        "selected_datasource_set": [
            {
                "name": item.get("name"),
                "score": item.get("score"),
                "likely_role": item.get("likely_role"),
                "selected_reason": item.get("selected_reason"),
                "risk": item.get("risk"),
            }
            for item in selected
        ],
        "covered_requirements": covered_requirements,
        "missing_requirements": missing_requirements,
        "query_dependency_coverage": {
            'covered': best['covered_dependencies'], 'missing': best['missing_dependencies'],
            'scope': 'named schema dependencies only; implicit semantics remain unverified',
        },
        "predicate_covered": predicate_covered,
        "join_candidates": join_candidates[:8],
        "join_path_risk": risk,
        "set_score": best["score"],
        "candidate_sets": [
            {
                "names": [str(item.get("name") or "") for item in candidate["items"]],
                "score": candidate["score"],
                "covered_requirements": candidate["covered"],
                "missing_requirements": candidate["missing"],
                "missing_query_dependencies": candidate['missing_dependencies'],
                "join_path_connected": candidate["connected"],
                "redundant_sources": candidate["redundant_sources"],
                "bridge_sources": [
                    str(item.get("name") or "")
                    for item in candidate["items"]
                    if int(item.get("index") or 0) in candidate["bridge_sources"]
                ],
            }
            for candidate in candidates[:5]
        ],
        "fairness_note": "Datasource set planning uses only question/schema/sample evidence.",
    }


def _recommended_plan_evidence(
    *,
    column_candidates: Sequence[Dict[str, Any]],
    datasource_plan: Dict[str, Any],
) -> Dict[str, Any]:
    selected_sources = {
        str(item.get("name") or "")
        for item in (datasource_plan.get("selected_datasource_set") or [])
    }
    output_candidates = [
        candidate
        for candidate in column_candidates
        if str(candidate.get("source") or "") in selected_sources
        and float(candidate.get("confidence") or 0) >= 0.7
    ]
    output_mappings: List[Dict[str, Any]] = []
    for required in datasource_plan.get("covered_requirements") or []:
        matching = [
            candidate
            for candidate in output_candidates
            if str(candidate.get("matched_required_column") or "") == str(required)
        ]
        if matching:
            best = max(matching, key=lambda item: float(item.get("confidence") or 0))
            output_mappings.append(
                {
                    "source": best.get("source"),
                    "table": best.get("table"),
                    "physical_column": best.get("physical_column"),
                    "required_output_alias": str(required),
                    "confidence": best.get("confidence"),
                }
            )
    return {
        "selected_datasources": sorted(selected_sources),
        "required_output_aliases": list(datasource_plan.get("covered_requirements") or []),
        "output_mappings": output_mappings,
        "output_column_candidates": output_candidates[:12],
        "join_candidates": list(datasource_plan.get("join_candidates") or [])[:8],
        "covered_requirements": list(datasource_plan.get("covered_requirements") or []),
        "missing_requirements": list(datasource_plan.get("missing_requirements") or []),
        "join_path_risk": str(datasource_plan.get("join_path_risk") or "medium"),
        "query_dependency_coverage": datasource_plan.get('query_dependency_coverage') or {},
        "instruction": (
            "Candidate evidence, not authority. Cover output AND filter/aggregate/membership dependencies. "
            "Resolve missing requirements; do not omit necessary sources merely to minimize their count."
        ),
    }


def validate_query_plan_payload(
    *,
    sql: str,
    question: str,
    required_columns: Sequence[str],
    datasource_specs: Sequence[Dict[str, Any]],
    table_profiles: Sequence[Dict[str, Any]],
    output_candidates: Sequence[Dict[str, Any]],
    predicate_candidates: Sequence[Dict[str, Any]],
    datasource_plan: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    base_validation = validate_candidate_sql(
        {
            "question": question,
            "candidate_sql": sql,
            "datasource_specs": list(datasource_specs),
        }
    )
    blocking: List[str] = []
    warnings: List[str] = []
    evidence: Dict[str, Any] = {}
    if not base_validation.get("valid"):
        blocking.append(str(base_validation.get("error") or base_validation.get("error_type") or "invalid_sql"))

    aliases = _sql_aliases(sql)
    alias_columns = _select_alias_columns(sql)
    required_norm = {str(col).strip().lower() for col in required_columns or [] if str(col).strip()}
    missing_aliases = sorted(required_norm - aliases)
    if missing_aliases:
        blocking.append("missing_required_aliases=" + ",".join(missing_aliases))
    evidence["aliases"] = sorted(aliases)

    known = _known_columns(table_profiles)
    identifiers = [col for col in _sql_identifiers(sql) if col.lower() in known]
    evidence["referenced_columns"] = identifiers[:40]
    high_output = _candidate_columns(output_candidates, min_confidence=0.70)
    high_predicates = _candidate_columns(predicate_candidates, min_confidence=0.72)
    question_tokens = _meaning_tokens(question)

    weak_output_columns: List[str] = []
    output_by_required: Dict[str, set[str]] = {}
    for row in output_candidates:
        required = str(row.get("matched_required_column") or row.get("required_column") or "").strip().lower()
        column = str(row.get("physical_column") or "").strip().lower()
        try:
            confidence = float(row.get("confidence") or 0)
        except Exception:
            confidence = 0.0
        if required and column and confidence >= 0.70:
            output_by_required.setdefault(required, set()).add(column)
    for alias in required_norm:
        physical = alias_columns.get(alias)
        if not physical:
            continue
        alias_candidates = output_by_required.get(alias, set())
        if not alias_candidates:
            continue
        if physical.lower() in alias_candidates or physical.lower() in high_output:
            continue
        if "id" in alias or "code" in alias:
            continue
        weak_output_columns.append(f"{alias}->{physical}")
    if weak_output_columns:
        blocking.append("weak_required_output_evidence=" + ",".join(weak_output_columns[:6]))

    risky_natural: List[str] = []
    for column in identifiers:
        col_l = column.lower()
        if _dirty_name_score(column) >= 2:
            continue
        info = known.get(col_l) or {}
        samples = [str(v) for v in (info.get("sample_values") or [])]
        col_tokens = _meaning_tokens(column)
        sample_tokens = _meaning_tokens(" ".join(samples))
        has_candidate_support = col_l in high_output or col_l in high_predicates
        has_question_support = bool((col_tokens | sample_tokens) & question_tokens)
        if _is_key_like(column) and required_norm and not any("id" in req or "code" in req for req in required_norm):
            warnings.append(f"key_like_output_or_join_column={column}")
        if not has_candidate_support and not has_question_support and re.search(r"[A-Za-z]{3,}", column):
            risky_natural.append(column)
    if risky_natural:
        blocking.append("weak_evidence_natural_columns=" + ",".join(sorted(set(risky_natural))[:6]))

    join_pairs = _sql_join_pairs(sql)
    weak_joins: List[str] = []
    mixed_natural_dirty_joins: List[str] = []
    for left, right in join_pairs:
        left_dirty = _dirty_name_score(left)
        right_dirty = _dirty_name_score(right)
        token_overlap = _meaning_tokens(left) & _meaning_tokens(right)
        if left_dirty == 0 and right_dirty == 0 and not token_overlap:
            weak_joins.append(f"{left}={right}")
        if (left_dirty >= 2 > right_dirty or right_dirty >= 2 > left_dirty) and (
            _is_key_like(left) or _is_key_like(right)
        ):
            mixed_natural_dirty_joins.append(f"{left}={right}")
    if weak_joins:
        blocking.append("weak_join_evidence=" + ",".join(weak_joins[:4]))
    if mixed_natural_dirty_joins:
        blocking.append("mixed_natural_dirty_join=" + ",".join(mixed_natural_dirty_joins[:4]))
    evidence["join_pairs"] = [f"{left}={right}" for left, right in join_pairs]

    if datasource_plan:
        evidence["datasource_plan"] = {
            "join_path_risk": datasource_plan.get("join_path_risk"),
            "missing_requirements": datasource_plan.get("missing_requirements"),
            "selected_datasource_set": datasource_plan.get("selected_datasource_set"),
        }
        if datasource_plan.get("join_path_risk") == "high":
            warnings.append("datasource_set_has_high_join_path_risk")

    risk_level = "low"
    if warnings:
        risk_level = "medium"
    if blocking:
        risk_level = "high"
    suggested = "SQL plan looks executable."
    if blocking:
        suggested = (
            "Revise SQL before execution: use required aliases exactly, prefer dirty physical columns "
            "with stronger sample/join evidence, and avoid weak natural-name substitutions."
        )
    elif warnings:
        suggested = "SQL can be executed, but verify key/id columns and join granularity."
    return {
        "valid": not blocking,
        "risk_level": risk_level,
        "blocking_issues": blocking,
        "warnings": warnings,
        "suggested_fix": suggested,
        "evidence_summary": evidence,
        "base_validation": base_validation,
        "fairness_note": "Plan validation uses only SQL text, question, required columns, schema/profile, and deterministic candidates.",
    }


@dataclass
class CoreToolContext:
    question: str
    datasource_specs: Sequence[Dict[str, Any]]
    required_columns: Sequence[str] = field(default_factory=list)
    semantic_context: str = ""
    preview_rows: int = 3
    sample_values: int = 2
    semantic_judge_mode: str = "off"
    semantic_judge_api_base: Optional[str] = None
    semantic_judge_api_key: Optional[str] = None
    semantic_judge_model: str = "gpt-4.1"
    vision_model: str = VISION_MODEL
    semantic_contract_mode: str = "enforce"
    semantic_observation_mode: str = "off"

    schema_context: Dict[str, Any] = field(init=False)
    sql_history: List[Dict[str, Any]] = field(default_factory=list, init=False)
    tool_call_history: List[Dict[str, Any]] = field(default_factory=list, init=False)
    semantic_judge_history: List[Dict[str, Any]] = field(default_factory=list, init=False)
    resolved_tool_policy: str = field(default="", init=False)
    query_context_cache: Dict[str, Any] = field(default_factory=dict, init=False)
    last_success: Optional[Dict[str, Any]] = field(default=None, init=False)
    # Neutral grid representation of the most recent image-table extraction,
    # kept so the result can be rendered to Excel with real merged cells (CSV
    # alone can't represent a form's merged/nested structure).
    last_structured_table: Optional[Dict[str, Any]] = field(default=None, init=False)
    last_sql: str = ""
    last_error: str = ""
    result_probe_cache: Dict[str, Any] = field(default_factory=dict, init=False)
    profile_samples: Dict[str, pd.DataFrame] = field(default_factory=dict, init=False, repr=False)
    grounded_evidence_cache: Optional[Dict[str, Any]] = field(default=None, init=False, repr=False)
    grounded_format_bridge_supported: bool = field(default=False, init=False)

    def __post_init__(self) -> None:
        if self.semantic_observation_mode not in {"off", "review"}:
            raise ValueError("semantic_observation_mode must be off or review")
        if self.semantic_contract_mode not in {"off", "observe", "enforce"}:
            raise ValueError("semantic_contract_mode must be off, observe, or enforce")
        self.schema_context = build_schema_context(self.datasource_specs)
        self.schema_context["tables"] = _table_profiles(
            self.datasource_specs,
            sample_values=self.sample_values,
            sample_cache=self.profile_samples,
        )
        self.schema_context["required_columns"] = list(self.required_columns)
        self.schema_context["instructions"] = [
            "Use only listed tables and columns.",
            "Required columns are output aliases; use AS to match them exactly.",
            "Infer dirty column meaning from names, dtype, sample values, and join hints.",
            "If semantic_column_hints appear, they are assisted-ablation metadata.",
            "Image datasources (type=image) are not SQL-queryable. To extract tabular "
            "data from an image, call extract_image_table with its path; use describe_image "
            "for a content summary when the image is a chart or figure.",
        ]

    def state_for_sql(self, sql: str = "") -> Dict[str, Any]:
        routing_decision = route_query(
            {
                "question": self.question,
                "datasource_specs": list(self.datasource_specs),
            }
        )
        analysis_plan = analyze_question(
            {
                "question": self.question,
                "datasource_specs": list(self.datasource_specs),
                "schema_context": self.schema_context,
            }
        )
        retrieval_context = build_retrieval_context(
            {
                "question": self.question,
                "datasource_specs": list(self.datasource_specs),
                "schema_context": self.schema_context,
                "analysis_plan": analysis_plan,
                "routing_decision": routing_decision,
            }
        )
        return {
            "question": self.question,
            "datasource_specs": list(self.datasource_specs),
            "schema_text": self.schema_context.get("schema_text", ""),
            "schema_context": self.schema_context,
            "output_mode": "data",
            "data_format": "csv",
            "analysis_plan": analysis_plan,
            "routing_decision": routing_decision,
            "retrieval_context": retrieval_context,
            "sql_history": list(self.sql_history),
            "candidate_sql": sql,
            "last_sql": self.last_sql or sql,
            "last_sql_error": self.last_error or None,
            "error_count": sum(1 for item in self.sql_history if not item.get("success")),
        }

    def inline_schema_text(self) -> str:
        return _json_compact(self.schema_payload())

    def schema_payload(self) -> Dict[str, Any]:
        return {
            "schema_text": self.schema_context.get("schema_text", ""),
            "join_hints": list(self.schema_context.get("join_hints", []) or []),
            "tables": list(self.schema_context.get("tables", []) or []),
            "required_columns": list(self.required_columns),
            "instructions": list(self.schema_context.get("instructions", []) or []),
            "semantic_context": self.semantic_context,
            "sql_dialect": sql_dialect_for_datasources(self.datasource_specs),
        }

    def measured_profiles(self) -> List[Dict[str, Any]]:
        from tableflow.extraction.core.measured_context import column_measurements

        row_counts = {table['name']: table.get('rows') for table in self.schema_context['tables']}
        return [{'table': name, **column_measurements(frame),
                 'complete': len(frame) == row_counts.get(name)}
                for name, frame in self.profile_samples.items()]

    def semantic_payload(self) -> Dict[str, Any]:
        candidates = infer_column_semantics(
            self.datasource_specs,
            question=self.question,
            required_columns=self.required_columns,
            sample_values=self.sample_values,
        )
        confident_keys = {
            (str(row.get("source")), str(row.get("table")), str(row.get("physical_column")))
            for row in candidates
        }
        uncertain_candidates: List[Dict[str, Any]] = []
        for row in _column_semantic_candidates(
            self.datasource_specs,
            question=self.question,
            required_columns=self.required_columns,
            sample_values=self.sample_values,
        ):
            key = (str(row.get("source")), str(row.get("table")), str(row.get("physical_column")))
            confidence = float(row.get("confidence") or 0)
            if key in confident_keys or confidence < 0.45:
                continue
            uncertain_candidates.append(
                {
                    **row,
                    "risk": "high",
                    "usage_note": "Uncertain hypothesis only; do not use without validating against samples or execution.",
                }
            )
            if len(uncertain_candidates) >= 8:
                break
        return {
            "candidates": candidates,
            "uncertain_candidates": uncertain_candidates,
            "usage_instruction": (
                "Use only high-confidence candidates directly. Treat candidates marked high risk "
                "as hypotheses that must be verified against samples or SQL results."
            ),
            "fairness_note": (
                "Candidates are inferred only from exposed table names, physical column names, "
                "dtypes, row counts, and sample values. No benchmark column mapping is used."
            ),
        }

    def query_semantics_payload(self) -> Dict[str, Any]:
        output_candidates = infer_column_semantics(
            self.datasource_specs,
            question=self.question,
            required_columns=self.required_columns,
            sample_values=self.sample_values,
        )
        predicate_requirements = _extract_predicate_requirements(self.question)
        predicate_candidates = _predicate_candidates(
            self.datasource_specs,
            question=self.question,
            sample_values=self.sample_values,
        )
        ranked = rank_datasources(
            self.datasource_specs,
            question=self.question,
            required_columns=self.required_columns,
            sample_values=self.sample_values,
        )
        join_counts = {
            str(row.get("name")): len(row.get("join_candidates") or [])
            for row in ranked
            if row.get("join_candidates")
        }
        payload: Dict[str, Any] = {
            "output_candidates": output_candidates,
            "predicate_requirements": predicate_requirements,
            "predicate_candidates": predicate_candidates,
            "coverage_summary": _coverage_summary(
                self.datasource_specs,
                output_candidates=output_candidates,
                predicate_candidates=predicate_candidates,
                join_candidates_by_source=join_counts,
            ),
            "usage_instruction": (
                "Use output_candidates for SELECT aliases and predicate_candidates for WHERE, "
                "GROUP BY, ORDER BY, DISTINCT, or LIMIT reasoning. Do not use candidates marked high risk "
                "without validating against samples or SQL execution."
            ),
            "fairness_note": (
                "Query semantics are inferred only from exposed question text, required columns, table names, "
                "physical column names, dtypes, row counts, and sample values. No benchmark answer metadata is used."
            ),
        }
        payload["semantic_judge"] = self._semantic_judge(payload)
        return payload

    def query_plan_hints_payload(self) -> Dict[str, Any]:
        output_candidates = infer_column_semantics(
            self.datasource_specs,
            question=self.question,
            required_columns=self.required_columns,
            sample_values=self.sample_values,
        )
        predicate_candidates = _predicate_candidates(
            self.datasource_specs,
            question=self.question,
            sample_values=self.sample_values,
        )
        predicate_requirements = _extract_predicate_requirements(self.question)
        datasource_plan = datasource_set_plan(
            self.datasource_specs,
            question=self.question,
            required_columns=self.required_columns,
            sample_values=self.sample_values,
            top_k=2,
        )
        return {
            "output_candidates": output_candidates,
            "predicate_requirements": predicate_requirements,
            "predicate_candidates": predicate_candidates,
            "datasource_plan": datasource_plan,
            "usage_instruction": (
                "Draft SQL, then call validate_query_plan before execute_sql. "
                "Do not execute high-risk plans; revise once using suggested_fix."
            ),
            "fairness_note": (
                "Hints use only question, required columns, physical schema/profile, sample values, "
                "and deterministic join/value evidence."
            ),
        }

    def prepare_query_context(self, aspects: Sequence[str]) -> Dict[str, Any]:
        supported = {
            "intent",
            "semantics",
            "datasources",
            "column_semantics",
            "predicate_semantics",
            "datasource_ranking",
            "datasource_set",
            "join_hints",
        }
        requested: List[str] = []
        for value in aspects:
            aspect = str(value or "").strip().lower()
            if aspect in supported and aspect not in requested:
                requested.append(aspect)
        if not requested:
            requested = ["intent", "semantics"]

        evidence: Dict[str, Any] = {}
        for aspect in requested:
            if aspect in self.query_context_cache:
                evidence[aspect] = self.query_context_cache[aspect]
                continue
            if aspect == "intent":
                value = analyze_question(
                    {
                        "question": self.question,
                        "datasource_specs": list(self.datasource_specs),
                        "schema_context": self.schema_context,
                    }
                )
            elif aspect == "semantics":
                value = {
                    "column_candidates": infer_column_semantics(
                        self.datasource_specs,
                        question=self.question,
                        required_columns=self.required_columns,
                        sample_values=self.sample_values,
                    )[:16],
                    "predicate_requirements": _extract_predicate_requirements(self.question)[:12],
                    "predicate_candidates": _predicate_candidates(
                        self.datasource_specs,
                        question=self.question,
                        sample_values=self.sample_values,
                    )[:16],
                }
            elif aspect == "datasources":
                ranked = rank_datasources(
                    self.datasource_specs, question=self.question,
                    required_columns=self.required_columns, sample_values=self.sample_values,
                )
                datasource_plan = datasource_set_plan(
                    self.datasource_specs,
                    question=self.question,
                    required_columns=self.required_columns,
                    sample_values=self.sample_values,
                    top_k=3,
                    _ranked=ranked,
                )
                value = {
                    "datasource_set_evidence": datasource_plan,
                    "join_hints": list(self.schema_context.get("join_hints", []) or [])[:16],
                    "ranked_datasources": ranked[:8],
                    "ranking_note": (
                        "Single-source ranking is secondary evidence. For multi-source SQL, use the "
                        "connected datasource_set_evidence instead of blindly taking the top ranked tables."
                    ),
                }
            elif aspect == "column_semantics":
                value = {
                    "candidates": infer_column_semantics(
                        self.datasource_specs,
                        question=self.question,
                        required_columns=self.required_columns,
                        sample_values=self.sample_values,
                    )[:16]
                }
            elif aspect == "predicate_semantics":
                value = {
                    "requirements": _extract_predicate_requirements(self.question)[:12],
                    "candidates": _predicate_candidates(
                        self.datasource_specs,
                        question=self.question,
                        sample_values=self.sample_values,
                    )[:16],
                }
            elif aspect == "datasource_ranking":
                value = {
                    "ranked_datasources": rank_datasources(
                        self.datasource_specs,
                        question=self.question,
                        required_columns=self.required_columns,
                        sample_values=self.sample_values,
                    )[:8]
                }
            elif aspect == "datasource_set":
                value = datasource_set_plan(
                    self.datasource_specs,
                    question=self.question,
                    required_columns=self.required_columns,
                    sample_values=self.sample_values,
                    top_k=3,
                )
            else:
                value = {"join_hints": list(self.schema_context.get("join_hints", []) or [])[:16]}
            self.query_context_cache[aspect] = value
            evidence[aspect] = value

        semantics = evidence.get("semantics") if isinstance(evidence.get("semantics"), dict) else {}
        datasources = evidence.get("datasources") if isinstance(evidence.get("datasources"), dict) else {}
        datasource_plan = (
            datasources.get("datasource_set_evidence")
            if isinstance(datasources.get("datasource_set_evidence"), dict)
            else {}
        )
        recommended_plan = _recommended_plan_evidence(
            column_candidates=list(semantics.get("column_candidates") or []),
            datasource_plan=datasource_plan,
        )
        return {
            "recommended_plan_evidence": recommended_plan,
            "requested_aspects": requested,
            "evidence": evidence,
            "available_aspects": sorted(supported),
            "usage_instruction": (
                "Treat this as evidence, not a final query plan. Select physical columns, "
                "datasources, joins, predicates, and aliases yourself, then call execute_sql. "
                "For multi-source queries, start from datasource_set_evidence.selected_datasource_set "
                "and prefer join evidence backed by value_overlap or normalized_key_overlap."
            ),
            "fairness_note": (
                "Evidence uses only the question, required output columns, exposed physical schema, "
                "dtypes, row counts, sample values, and deterministic name/value overlap."
            ),
        }

    def datasource_set_plan_payload(self) -> Dict[str, Any]:
        return datasource_set_plan(
            self.datasource_specs,
            question=self.question,
            required_columns=self.required_columns,
            sample_values=self.sample_values,
            top_k=2,
        )

    def validate_query_plan(self, sql: str) -> Dict[str, Any]:
        hints = self.query_plan_hints_payload()
        return validate_query_plan_payload(
            sql=sql,
            question=self.question,
            required_columns=self.required_columns,
            datasource_specs=self.datasource_specs,
            table_profiles=list(self.schema_context.get("tables", []) or []),
            output_candidates=list(hints.get("output_candidates") or []),
            predicate_candidates=list(hints.get("predicate_candidates") or []),
            datasource_plan=hints.get("datasource_plan") if isinstance(hints.get("datasource_plan"), dict) else None,
        )

    def _semantic_judge(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        mode = (self.semantic_judge_mode or "off").strip().lower()
        if mode != "llm":
            return {"mode": mode or "off", "applied": False}
        if not self.semantic_judge_api_base or not self.semantic_judge_api_key:
            return {
                "mode": "llm",
                "applied": False,
                "error": "missing_semantic_judge_api_config",
            }
        judge_input = {
            "question": self.question,
            "required_columns": list(self.required_columns),
            "output_candidates": payload.get("output_candidates", [])[:20],
            "predicate_requirements": payload.get("predicate_requirements", [])[:12],
            "predicate_candidates": payload.get("predicate_candidates", [])[:20],
            "coverage_summary": payload.get("coverage_summary", {}),
        }
        messages = [
            {
                "role": "system",
                "content": (
                    "You judge SQL semantic candidates using only the provided fair schema/sample evidence. "
                    "Do not invent columns. Do not use benchmark gold answers. Return compact JSON only."
                ),
            },
            {
                "role": "user",
                "content": (
                    "Rerank and annotate these SQL extraction semantic candidates. "
                    "Return JSON with keys: output_candidate_notes, predicate_candidate_notes, risks. "
                    "Each note should reference existing physical_column/table/source values only.\n"
                    + json.dumps(judge_input, ensure_ascii=False, default=str)
                ),
            },
        ]
        try:
            response = requests.post(
                self.semantic_judge_api_base.rstrip("/") + "/chat/completions",
                headers={"Authorization": f"Bearer {self.semantic_judge_api_key}"},
                json={
                    "model": self.semantic_judge_model or "gpt-4.1",
                    "messages": messages,
                    "temperature": 0,
                    "response_format": {"type": "json_object"},
                },
                timeout=60,
            )
            response.raise_for_status()
            data = response.json()
            content = str(data.get("choices", [{}])[0].get("message", {}).get("content") or "{}")
            try:
                parsed = json.loads(content)
            except Exception:
                parsed = {"raw": content[:1000]}
            usage = data.get("usage") or {}
            input_tokens = int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0)
            output_tokens = int(usage.get("completion_tokens") or usage.get("output_tokens") or 0)
            item = {
                "mode": "llm",
                "applied": True,
                "model": self.semantic_judge_model,
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "cost": round(input_tokens * 2.0 / 1_000_000 + output_tokens * 8.0 / 1_000_000, 8),
                "notes": parsed,
            }
            self.semantic_judge_history.append(item)
            return item
        except Exception as exc:
            item = {"mode": "llm", "applied": False, "error": str(exc)[:240]}
            self.semantic_judge_history.append(item)
            return item

    def record_tool_call(self, name: str, args: Dict[str, Any], response: Dict[str, Any]) -> Dict[str, Any]:
        payload = _parse_tool_content(response)
        self.tool_call_history.append(
            {
                "index": len(self.tool_call_history) + 1,
                "tool": name,
                "timestamp": round(time.time(), 3),
                "args": _summarize_tool_args(args),
                "is_error": bool(response.get("isError")),
                "summary": _summarize_tool_payload(payload),
            }
        )
        return response

    def execute_sql(self, sql: str) -> Dict[str, Any]:
        sql = str(sql or "").strip().rstrip(";")
        self.last_success = None
        validation = validate_candidate_sql(self.state_for_sql(sql))
        if not validation.get("valid"):
            return self._record_failure(
                sql,
                str(validation.get("error_type") or "validation_error"),
                str(validation.get("error_message") or "SQL validation failed."),
            )
        contract = {"blocking_violations": [], "warnings": []}
        if self.semantic_contract_mode != "off":
            contract = inspect_query_contract(
                self.question, sql,
                dialect=sql_dialect_for_datasources(self.datasource_specs),
            )
        if self.semantic_contract_mode == "enforce" and contract["blocking_violations"]:
            return self._record_failure(
                sql, "semantic_contract_violation",
                " ".join(contract["blocking_violations"]), recoverable=True,
            )
        try:
            payload = execute_sql_payload(self.datasource_specs, sql)
        except Exception as exc:
            classified = classify_error(str(exc))
            return self._record_failure(
                sql,
                str(classified.get("error_type") or "execution_error"),
                str(exc),
            )

        rows = payload.get("data") or []
        columns = [str(col) for col in payload.get("columns") or []]
        contract_policies = {
            "capability_aggregated",
            "direct_fast",
            "repair_specialist",
        }
        alias_renames: Dict[str, str] = {}
        if self.resolved_tool_policy in contract_policies:
            alias_renames = _required_alias_renames(columns, self.required_columns)
            if alias_renames:
                columns = [alias_renames.get(column, column) for column in columns]
                rows = [
                    {alias_renames.get(str(key), str(key)): value for key, value in row.items()}
                    if isinstance(row, dict)
                    else row
                    for row in rows
                ]
        normalized_columns = {column.strip().lower() for column in columns}
        missing_required = [
            str(column)
            for column in self.required_columns
            if str(column).strip().lower() not in normalized_columns
        ]
        if self.resolved_tool_policy in contract_policies and missing_required:
            return self._record_failure(
                sql,
                "missing_required_columns",
                f"Final SELECT is missing required aliases: {missing_required}",
                recoverable=True,
            )
        result = {
            "success": True,
            "sql": sql,
            "row_count": int(payload.get("row_count") or 0),
            "columns": columns,
            "preview": _preview_rows(rows, self.preview_rows),
            "warnings": [*(validation.get("warnings") or []), *contract["warnings"]],
            "query_contract": contract,
        }
        if payload.get('dataframe') is not None and all(
            str(spec.get('type') or '').lower() in {'csv', 'sqlite', 'parquet'} for spec in self.datasource_specs
        ):
            try:
                diagnostics = inspect_null_origins(
                    sql, payload['dataframe'], list(self.schema_context.get('tables') or []),
                    execute_probe=lambda query: execute_sql_payload(self.datasource_specs, query),
                    cache=self.result_probe_cache, samples_enabled=self.sample_values > 0,
                )
            except Exception as exc:
                diagnostics = {'mode': 'observe', 'probe_status': 'unverified',
                               'reason': type(exc).__name__, 'warnings': []}
            completeness = inspect_required_nulls(payload['dataframe'], self.required_columns,
                                                 alias_renames=alias_renames)
            if completeness:
                diagnostics = {**diagnostics, 'mode': 'observe',
                    'fully_null_required_outputs': completeness['fully_null_required_outputs'],
                    'warnings': [*(diagnostics.get('warnings') or []), *completeness['warnings']]}
            metrics = inspect_documented_metrics(payload['dataframe'], self.semantic_context,
                                                  alias_renames=alias_renames)
            if metrics:
                diagnostics = {**diagnostics, 'mode': 'observe',
                    'documented_metric_equations': metrics['documented_metric_equations'],
                    'warnings': [*(diagnostics.get('warnings') or []), *metrics['warnings']]}
            if diagnostics:
                result['result_quality'] = diagnostics
                result['warnings'].extend(diagnostics['warnings'])
        if self.semantic_observation_mode == "review":
            from ..core.semantic_observations import inspect_sql_activity
            try:
                activity = inspect_sql_activity(sql, self.profile_samples, question=self.question,
                    result_row_count=result['row_count'], result_rows=rows)
            except (ValueError, TypeError, duckdb.Error) as exc:
                activity = {"status": "unverified", "error_type": type(exc).__name__, "review_required": False}
            result.setdefault("result_quality", {})["semantic_observations"] = activity
        if alias_renames:
            result["warnings"] = [
                *result["warnings"],
                "Normalized semantically equivalent output aliases to the required output contract: "
                + json.dumps(alias_renames, ensure_ascii=False),
            ]
        self.last_sql = sql
        self.last_error = ""
        self.sql_history.append({**result, "source": "core_execute_sql"})
        self.last_success = {
            "sql": sql,
            "data": rows,
            "columns": result["columns"],
            "row_count": result["row_count"],
        }
        if self.resolved_tool_policy in {
            "capability_aggregated",
            "repair_specialist",
        } and result["row_count"] == 0:
            result["diagnosis"] = self.diagnose()
            return _ok(
                {
                    **result,
                    "success": False,
                    "error_type": "empty_result",
                    "repair_required": True,
                    "repair_instruction": (
                        "Make one evidence-based repair. If the recommended join requires normalization, "
                        "change the join expression; do not merely add DISTINCT or IS NOT NULL."
                    ),
                }
            )
        return _ok(result)

    def diagnose(self) -> Dict[str, Any]:
        if not self.last_success:
            return {
                "success": False,
                "diagnosis": "No successful SQL execution yet.",
                "last_error": self.last_error,
                "sql_history": self.sql_history[-3:],
            }
        columns = [str(c) for c in self.last_success.get("columns") or []]
        required = [str(c) for c in self.required_columns or []]
        missing = [col for col in required if col not in columns]
        row_count = int(self.last_success.get("row_count") or 0)
        sql = str(self.last_success.get("sql") or "")
        sql_lower = sql.lower()
        predicate_candidates = _predicate_candidates(
            self.datasource_specs,
            question=self.question,
            sample_values=self.sample_values,
        )[:8]
        hints: List[str] = []
        repair_reason = ""
        if missing:
            hints.append(f"Missing required output aliases: {missing}.")
            repair_reason = "required_alias_mismatch"
        if row_count == 0:
            hints.extend(
                [
                    "Last SQL returned zero rows; check whether WHERE filters are too strict.",
                    "If the query joins tables, check whether the join key or join type filters out all rows.",
                    "For string filters, check casing, whitespace, abbreviations, and sample values before relaxing.",
                ]
            )
            if predicate_candidates:
                top_predicates = [
                    f"{row.get('table')}.{row.get('physical_column')} for {row.get('requirement', {}).get('phrase')}"
                    for row in predicate_candidates[:4]
                ]
                hints.append("Predicate-aware candidates to verify: " + "; ".join(top_predicates))
            repair_reason = repair_reason or "empty_result"
            datasource_plan = datasource_set_plan(
                self.datasource_specs,
                question=self.question,
                required_columns=self.required_columns,
                sample_values=self.sample_values,
                top_k=3,
            )
            recommended_plan = _recommended_plan_evidence(
                column_candidates=infer_column_semantics(
                    self.datasource_specs,
                    question=self.question,
                    required_columns=self.required_columns,
                    sample_values=self.sample_values,
                ),
                datasource_plan=datasource_plan,
            )
            recommended_pairs = {
                (
                    str(candidate.get("left_column") or "").lower(),
                    str(candidate.get("right_column") or "").lower(),
                )
                for candidate in recommended_plan.get("join_candidates") or []
            }
            actual_pairs = {(left.lower(), right.lower()) for left, right in _sql_join_pairs(sql)}
            if actual_pairs and recommended_pairs and not (
                actual_pairs & recommended_pairs
                or {(right, left) for left, right in actual_pairs} & recommended_pairs
            ):
                hints.insert(
                    0,
                    "The executed JOIN is not supported by the recommended value-backed join evidence; "
                    "replace the join path rather than adding DISTINCT or another filter.",
                )
        if " join " in sql_lower and "distinct" not in sql_lower:
            hints.append("Join query may duplicate rows; consider DISTINCT or grouping if the question asks unique entities.")
        if any(word in self.question.lower() for word in ("distinct", "unique")) and "distinct" not in sql_lower:
            hints.append("Question asks for distinct/unique values; verify whether SELECT DISTINCT is required.")
        if any(word in self.question.lower() for word in ("top", "highest", "lowest", "first", "last")) and "order by" not in sql_lower:
            hints.append("Question appears order-sensitive; verify ORDER BY and LIMIT.")
        if required and not missing:
            hints.append("Required output aliases are present; verify values, row count, ordering, and aggregation grain.")
        if not hints:
            hints.append("Last SQL executed; verify row count and selected columns against the question.")
        payload = {
            "success": True,
            "last_sql": self.last_success.get("sql"),
            "row_count": row_count,
            "columns": columns,
            "diagnosis": hints,
            "repair_reason": repair_reason or "verify_result",
            "predicate_candidates": predicate_candidates,
        }
        if row_count == 0:
            payload["recommended_plan_evidence"] = recommended_plan
        if self.sql_history:
            self.sql_history[-1]["diagnosis"] = hints
            self.sql_history[-1]["repair_reason"] = payload["repair_reason"]
        return payload

    def _record_failure(
        self,
        sql: str,
        error_type: str,
        error: str,
        *,
        recoverable: bool = False,
    ) -> Dict[str, Any]:
        self.last_sql = sql or self.last_sql
        self.last_error = error
        item = {
            "success": False,
            "sql": sql,
            "error_type": error_type,
            "error": error,
            "source": "core_execute_sql",
        }
        if self.resolved_tool_policy in {
            "capability_aggregated",
            "direct_fast",
            "repair_specialist",
        }:
            item["repair_context"] = self._failure_context(error_type)
        self.sql_history.append(item)
        return _ok(item) if recoverable else _err(item)

    def _failure_context(self, error_type: str) -> Dict[str, Any]:
        available_schema = [
            {
                "table": str(table.get("name") or ""),
                "columns": [
                    str(column.get("name") or "")
                    for column in (table.get("columns") or [])
                    if isinstance(column, dict)
                ][:30],
            }
            for table in (self.schema_context.get("tables") or [])
            if isinstance(table, dict)
        ][:8]
        guidance = {
            "missing_column": "Use only a physical column listed in available_schema.",
            "ambiguous_column": "Qualify the column with its real table name or alias.",
            "type_mismatch": "Check dtype and sample values before casting or comparing.",
            "syntax_error": "Repair only the reported SQL syntax issue.",
            "validation_error": "Use a single read-only SELECT or WITH statement.",
            "missing_required_columns": "Add exact required output aliases to the final SELECT.",
        }.get(error_type, "Repair only from the reported error and available schema evidence.")
        return {
            "available_schema": available_schema,
            "required_output_aliases": list(self.required_columns),
            "suggested_action": guidance,
        }


def build_core_mcp_server(ctx: CoreToolContext, tool_names: Optional[set[str]] = None) -> Any:
    def enabled(name: str) -> bool:
        return tool_names is None or f"mcp__table_sql__{name}" in tool_names or name in tool_names

    @tool("analyze_question", "Analyze query intent such as join, aggregation, ordering, distinct, and limit.", {})
    async def analyze_question_tool(args: Dict[str, Any]) -> Dict[str, Any]:
        _ = args
        response = _ok(ctx.state_for_sql("").get("analysis_plan", {}))
        return ctx.record_tool_call("analyze_question", args, response)

    @tool("get_schema_context", "Return schema text, table profiles, samples, and join hints.", {})
    async def get_schema_context(args: Dict[str, Any]) -> Dict[str, Any]:
        _ = args
        response = _ok(ctx.schema_payload())
        return ctx.record_tool_call("get_schema_context", args, response)

    @tool("infer_column_semantics", "Infer physical column meanings from fair schema, dtype, and sample values.", {})
    async def infer_column_semantics_tool(args: Dict[str, Any]) -> Dict[str, Any]:
        _ = args
        response = _ok(ctx.semantic_payload())
        return ctx.record_tool_call("infer_column_semantics", args, response)

    @tool("infer_query_semantics", "Infer output, predicate, ordering, distinct, and coverage semantics from fair schema/sample information.", {})
    async def infer_query_semantics_tool(args: Dict[str, Any]) -> Dict[str, Any]:
        _ = args
        response = _ok(ctx.query_semantics_payload())
        return ctx.record_tool_call("infer_query_semantics", args, response)

    @tool("infer_query_plan_hints", "Return compact output, predicate, and datasource-set hints for SQL plan validation.", {})
    async def infer_query_plan_hints(args: Dict[str, Any]) -> Dict[str, Any]:
        _ = args
        response = _ok(ctx.query_plan_hints_payload())
        return ctx.record_tool_call("infer_query_plan_hints", args, response)

    @tool(
        "prepare_query_context",
        "Optionally gather compact deterministic intent, semantic, datasource-ranking, set-coverage, and join "
        "evidence when the inline schema is insufficient. This tool returns evidence only; it never generates, "
        "executes, validates, or repairs SQL.",
        {},
    )
    async def prepare_query_context_tool(args: Dict[str, Any]) -> Dict[str, Any]:
        response = _ok(ctx.prepare_query_context(["intent", "semantics", "datasources"]))
        return ctx.record_tool_call("prepare_query_context", args, response)

    @tool("rank_datasources", "Rank datasources using only fair schema/sample information.", {})
    async def rank_datasources_tool(args: Dict[str, Any]) -> Dict[str, Any]:
        _ = args
        response = _ok(
            {
                "ranked_datasources": rank_datasources(
                    ctx.datasource_specs,
                    question=ctx.question,
                    required_columns=ctx.required_columns,
                    sample_values=ctx.sample_values,
                )
            }
        )
        return ctx.record_tool_call("rank_datasources", args, response)

    @tool("plan_datasource_set", "Choose a datasource set using output, predicate, join, and sample coverage.", {})
    async def plan_datasource_set(args: Dict[str, Any]) -> Dict[str, Any]:
        _ = args
        response = _ok(ctx.datasource_set_plan_payload())
        return ctx.record_tool_call("plan_datasource_set", args, response)

    @tool("suggest_join_hints", "Return deterministic join hints inferred from column names and value overlap.", {})
    async def suggest_join_hints(args: Dict[str, Any]) -> Dict[str, Any]:
        _ = args
        response = _ok({"join_hints": list(ctx.schema_context.get("join_hints", []) or [])})
        return ctx.record_tool_call("suggest_join_hints", args, response)

    @tool("validate_sql", "Validate SQL safety and return non-fatal planning warnings.", {"sql": str})
    async def validate_sql(args: Dict[str, Any]) -> Dict[str, Any]:
        sql = str(args.get("sql", "") or "")
        response = _ok(validate_candidate_sql(ctx.state_for_sql(sql)))
        return ctx.record_tool_call("validate_sql", args, response)

    @tool("validate_query_plan", "Validate SELECT aliases, physical columns, predicates, and joins before execution.", {"sql": str})
    async def validate_query_plan(args: Dict[str, Any]) -> Dict[str, Any]:
        sql = str(args.get("sql", "") or "")
        response = _ok(ctx.validate_query_plan(sql))
        return ctx.record_tool_call("validate_query_plan", args, response)

    @tool("execute_sql", "Validate and execute read-only SQL against the datasources.", {"sql": str})
    async def execute_sql(args: Dict[str, Any]) -> Dict[str, Any]:
        response = ctx.execute_sql(str(args.get("sql", "") or ""))
        return ctx.record_tool_call("execute_sql", args, response)

    @tool("diagnose_sql_result", "Diagnose the most recent SQL result using required columns and runtime metadata.", {})
    async def diagnose_sql_result(args: Dict[str, Any]) -> Dict[str, Any]:
        _ = args
        response = _ok(ctx.diagnose())
        return ctx.record_tool_call("diagnose_sql_result", args, response)

    @tool(
        "describe_image",
        "Describe an image (chart/figure/table) in Chinese using the configured vision model. "
        "Use this to understand the content of an image datasource.",
        {"path": str},
    )
    async def describe_image_tool(args: Dict[str, Any]) -> Dict[str, Any]:
        path = str(args.get("path", "") or "")
        resolved = _safe_path(path)
        if resolved is None:
            response = _err({"path": path, "error": "image not found"})
        else:
            desc = _describe_image(str(resolved), model=ctx.vision_model)
            normalized = str(desc or "").strip()
            is_table_marker = normalized.upper() == "TABLE_IMAGE"
            is_backend_placeholder = normalized.startswith("[")
            if normalized and not is_table_marker and not is_backend_placeholder:
                output_column = (
                    str(ctx.required_columns[0])
                    if len(ctx.required_columns) == 1
                    else "description"
                )
                ctx.last_success = {
                    "sql": f"-- described image: {resolved.name}",
                    "data": [{output_column: normalized}],
                    "columns": [output_column],
                    "row_count": 1,
                }
                ctx.last_error = ""
            response = _ok(
                {
                    "path": str(resolved),
                    "description": desc,
                    "result_registered": bool(
                        normalized
                        and not is_table_marker
                        and not is_backend_placeholder
                    ),
                    "next_action": (
                        "call extract_image_table"
                        if is_table_marker
                        else "return the registered description result"
                    ),
                }
            )
        return ctx.record_tool_call("describe_image", args, response)

    @tool(
        "extract_image_table",
        "Extract a table/form from an image into structured data, preserving "
        "merged cells and nested headers. Returns the table's columns and row "
        "count. Use this to turn an image datasource into queryable tabular data.",
        {"path": str},
    )
    async def extract_image_table_tool(args: Dict[str, Any]) -> Dict[str, Any]:
        path = str(args.get("path", "") or "")
        resolved = _safe_path(path)
        if resolved is None:
            response = _err({"path": path, "error": "image not found"})
            return ctx.record_tool_call("extract_image_table", args, response)

        table = _extract_image_table_structured(str(resolved), model=ctx.vision_model)
        from tableflow.core.table_repr import render_markdown, to_rows_columns

        payload: Dict[str, Any] = {"path": str(resolved)}
        if table and table.get("cells"):
            columns, data = to_rows_columns(table)
            # Register as the run's result so an image source yields structured
            # data without needing execute_sql against a non-existent table.
            ctx.last_success = {
                "sql": f"-- extracted from image: {resolved.name}",
                "data": data,
                "columns": columns,
                "row_count": len(data),
            }
            ctx.last_error = ""
            # Keep the full grid (with merge spans) for Excel rendering.
            ctx.last_structured_table = table
            payload["markdown"] = render_markdown(table)
            payload["columns"] = columns
            payload["row_count"] = len(data)
            payload["n_rows"] = table.get("n_rows")
            payload["n_cols"] = table.get("n_cols")
        else:
            payload["markdown"] = ""
            payload["note"] = "no table structure detected in image"
        response = _ok(payload)
        return ctx.record_tool_call("extract_image_table", args, response)

    @tool(
        "image_metadata",
        "Return basic image metadata (size in bytes, extension, dimensions if PIL is available).",
        {"path": str},
    )
    async def image_metadata_tool(args: Dict[str, Any]) -> Dict[str, Any]:
        path = str(args.get("path", "") or "")
        resolved = _safe_path(path)
        if resolved is None:
            response = _err({"path": path, "error": "image not found"})
        else:
            response = _ok(_image_metadata(str(resolved)))
        return ctx.record_tool_call("image_metadata", args, response)

    all_tools = [
        ("analyze_question", analyze_question_tool),
        ("get_schema_context", get_schema_context),
        ("infer_column_semantics", infer_column_semantics_tool),
        ("infer_query_semantics", infer_query_semantics_tool),
        ("infer_query_plan_hints", infer_query_plan_hints),
        ("prepare_query_context", prepare_query_context_tool),
        ("rank_datasources", rank_datasources_tool),
        ("plan_datasource_set", plan_datasource_set),
        ("suggest_join_hints", suggest_join_hints),
        ("validate_sql", validate_sql),
        ("validate_query_plan", validate_query_plan),
        ("execute_sql", execute_sql),
        ("diagnose_sql_result", diagnose_sql_result),
        ("describe_image", describe_image_tool),
        ("extract_image_table", extract_image_table_tool),
        ("image_metadata", image_metadata_tool),
    ]
    selected_tools = [tool_obj for name, tool_obj in all_tools if enabled(name)]
    for tool_obj in selected_tools:
        original_handler = tool_obj.handler
        tool_name = tool_obj.name

        async def timed_handler(
            args: Dict[str, Any],
            *,
            _handler=original_handler,
            _name=tool_name,
        ) -> Dict[str, Any]:
            started_at = time.time()
            started_perf = time.perf_counter()
            try:
                return await _handler(args)
            finally:
                duration_ms = round((time.perf_counter() - started_perf) * 1000, 3)
                for item in reversed(ctx.tool_call_history):
                    if item.get("tool") == _name and "handler_duration_ms" not in item:
                        item["handler_started_at"] = round(started_at, 3)
                        item["handler_duration_ms"] = duration_ms
                        break

        tool_obj.handler = timed_handler
    return create_sdk_mcp_server(
        name="table_sql",
        version="2.1.0",
        tools=selected_tools,
    )
