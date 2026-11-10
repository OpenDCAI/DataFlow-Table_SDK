"""Run HDR-Bench against the product SDK (restored from d2929c7)."""

from __future__ import annotations

import argparse
import asyncio
import csv
import io
import json
import math
import os
import re
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from tableflow.extraction.agents.hybrid_sql_agent import HybridSQLAgent
from tableflow.extraction.agents.sql_agent import ClaudeSQLAgent
from tableflow.extraction.agents.openai_sql_agent import OpenAISQLAgent
from tableflow.extraction.config import ExtractionConfig


LEVEL_DIRS = {
    "l0": "universe_l0",
    "l1": "universe_b/l1",
    "l2": "universe_b/l2",
    "l3": "universe_b/l3/full",
}


class AuthError(RuntimeError):
    """Raised when the SDK runner cannot find Claude/Anthropic credentials."""


def preflight(args: argparse.Namespace) -> Dict[str, Any]:
    """Check original sample loading and real schema access without a model."""
    from tableflow.extraction.core.native_engine import build_native_schema_text

    root = Path(args.bench_root)
    cases = sorted(p for p in root.iterdir() if p.is_dir() and not p.name.startswith("_"))
    cases = cases[args.case_offset:]
    if args.limit:
        cases = cases[:args.limit]
    rows = []
    for directory in cases:
        variant = directory / "variants" / args.variant
        if not variant.is_dir():
            continue
        for level in args.levels.split(","):
            level = level.strip()
            if level not in LEVEL_DIRS:
                raise ValueError(f"Unknown HDRBench level: {level}")
            case = load_case(variant, level)
            specs = build_datasource_specs(case)
            schema = build_native_schema_text(specs)
            if not schema.strip() or not case["question"]:
                raise ValueError(f"Missing question or schema: {directory.name}/{level}")
            rows.append({"case_id": case["case_id"], "level": level, "datasources": len(specs)})
    if not rows:
        raise ValueError("No HDRBench tasks selected.")
    result = {"status": "ready", "model_calls": 0, "tasks": len(rows), "checks": rows}
    output = Path(args.results_root) / args.run_name / "preflight.json"
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(result, indent=2), encoding="utf-8")
    return result


def _load_settings(path: Optional[str]) -> Dict[str, Any]:
    if not path:
        return {}
    p = Path(path)
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _has_auth(settings: Dict[str, Any]) -> bool:
    if os.getenv("ANTHROPIC_AUTH_TOKEN") or os.getenv("ANTHROPIC_API_KEY"):
        return True
    if os.getenv("TABLEFLOW_CLAUDE_AUTH_TOKEN"):
        return True
    if settings.get("anthropicAuthToken"):
        return True
    overrides = settings.get("modelOverrides") or {}
    return any(isinstance(v, dict) and v.get("apiKey") for v in overrides.values())


def _sdk_model_for_report(requested_model: str, settings: Dict[str, Any]) -> str:
    if requested_model.startswith("claude-"):
        return requested_model
    overrides = settings.get("modelOverrides") or {}
    if isinstance(overrides, dict):
        for model_name in overrides:
            if str(model_name).startswith("claude-"):
                return str(model_name)
    return requested_model


def _parse_case_card(path: Path) -> str:
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()
    for idx, line in enumerate(lines):
        if line.startswith("## Question") and idx + 1 < len(lines):
            return lines[idx + 1].strip()
    return ""


def load_case(case_path: Path, level: str) -> Dict[str, Any]:
    seed_id = case_path.parents[1].name
    question = _parse_case_card(case_path / "case_card.md")
    public_manifest = json.loads((case_path / "manifest_public.json").read_text(encoding="utf-8"))
    deliverable_spec = public_manifest.get("deliverable_spec", {})
    gold_csv = (case_path / "universe_l0" / "gold.csv").read_text(encoding="utf-8")
    gold_sql = (case_path / "universe_l0" / "gold.sql").read_text(encoding="utf-8").strip()
    data_dir = case_path / LEVEL_DIRS[level]
    if not data_dir.exists():
        raise FileNotFoundError(f"missing level dir: {data_dir}")
    payload = {
        "case_id": seed_id,
        "level": level,
        "question": question,
        "data_dir": str(data_dir.resolve()),
        "gold_csv": gold_csv,
        "gold_sql": gold_sql,
        "deliverable_spec": deliverable_spec,
    }
    if level in {"l1", "l2"}:
        payload["manifest_dirty_path"] = str((case_path / "universe_b" / "manifest_dirty.json").resolve())
    return payload


def build_datasource_specs(
    case: Dict[str, Any],
    *,
    l3_top_k: int = 0,
    use_column_mapping_hints: bool = False,
) -> List[Dict[str, Any]]:
    if case["level"] in {"l1", "l2"} or (
        case["level"] == "l3" and case.get("use_manifest_registry")
    ):
        specs = _from_registry(case, use_column_mapping_hints=use_column_mapping_hints)
        if specs:
            case["datasource_source"] = "manifest_registry"
            return specs
    case["datasource_source"] = "directory_scan"
    specs = _scan_directory(Path(case["data_dir"]))
    if case["level"] == "l3" and l3_top_k > 0 and len(specs) > l3_top_k:
        selected, scored = select_datasources(
            specs,
            question=str(case.get("question") or ""),
            required_columns=case.get("deliverable_spec", {}).get("required_columns", []),
            top_k=l3_top_k,
        )
        case["datasource_source"] = f"heuristic_top_{l3_top_k}"
        case["datasource_selection_scores"] = scored
        return selected
    return specs


def _from_registry(case: Dict[str, Any], *, use_column_mapping_hints: bool = False) -> List[Dict[str, Any]]:
    manifest_path = Path(case.get("manifest_dirty_path", ""))
    if not manifest_path.exists():
        return []
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    registry = (manifest.get("table_registry_by_split") or {}).get(case["level"], {})
    column_mapping = (manifest.get("column_mapping_by_split") or {}).get(case["level"], {})
    specs: List[Dict[str, Any]] = []
    data_dir = Path(case["data_dir"])
    for logical_name, info in sorted(registry.items()):
        file_name = str((info or {}).get("file") or "")
        if not file_name:
            continue
        spec = _spec_for_registered_file(data_dir / file_name, str(logical_name))
        if spec:
            spec["id"] = len(specs) + 1
            hints = column_mapping.get(str(logical_name)) if isinstance(column_mapping, dict) else None
            if use_column_mapping_hints and isinstance(hints, dict) and hints:
                spec["column_hints"] = [
                    {"meaning": str(canonical), "column": str(dirty)}
                    for canonical, dirty in sorted(hints.items())
                ]
            specs.append(spec)
    return specs


def _scan_directory(data_dir: Path) -> List[Dict[str, Any]]:
    excluded = {
        "gold.csv",
        "gold.sql",
        "manifest_l0.json",
        "manifest_dirty.json",
        "manifest_public.json",
        "manifest_private.json",
    }
    specs: List[Dict[str, Any]] = []
    for path in sorted(data_dir.iterdir()):
        if path.is_dir() or path.name.lower() in excluded:
            continue
        for spec in _specs_for_file(path, path.stem):
            spec["id"] = len(specs) + 1
            specs.append(spec)
    if not specs:
        raise FileNotFoundError(f"no datasource files under {data_dir}")
    return specs


def _sqlite_tables(path: Path) -> List[str]:
    import sqlite3

    with sqlite3.connect(str(path)) as conn:
        tables = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
    return [str(row[0]) for row in tables]


def _specs_for_file(path: Path, logical_name: str) -> List[Dict[str, Any]]:
    suffix = path.suffix.lower()
    if suffix in {".sqlite", ".db", ".sqlite3"}:
        return [
            {
                "name": table_name,
                "type": "sqlite",
                "connection_config": {
                    "database_path": str(path.resolve()),
                    "table_name": table_name,
                },
            }
            for table_name in _sqlite_tables(path)
        ]
    if suffix == ".csv":
        return [
            {
                "name": logical_name,
                "type": "csv",
                "connection_config": {"file_path": str(path.resolve()), "table_name": logical_name},
            }
        ]
    if suffix == ".parquet":
        return [
            {
                "name": logical_name,
                "type": "parquet",
                "connection_config": {"file_path": str(path.resolve()), "table_name": logical_name},
            }
        ]
    if suffix in {".png", ".jpg", ".jpeg", ".bmp", ".webp"}:
        return [
            {
                "name": logical_name,
                "type": "image",
                "connection_config": {"file_path": str(path.resolve())},
            }
        ]
    return []


def _spec_for_registered_file(path: Path, logical_name: str) -> Optional[Dict[str, Any]]:
    suffix = path.suffix.lower()
    if suffix in {".sqlite", ".db", ".sqlite3"}:
        names = _sqlite_tables(path)
        if logical_name not in names:
            return None
        return {
            "name": logical_name,
            "type": "sqlite",
            "connection_config": {
                "database_path": str(path.resolve()),
                "table_name": logical_name,
            },
        }
    specs = _specs_for_file(path, logical_name)
    return specs[0] if specs else None


TOKEN_RE = re.compile(r"[A-Za-z0-9_]+")


def _tokens(text: str) -> set[str]:
    return {x.lower() for x in TOKEN_RE.findall(text or "") if len(x) > 1}


def select_datasources(
    specs: Sequence[Dict[str, Any]],
    *,
    question: str,
    required_columns: Sequence[str],
    top_k: int,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    from tableflow.extraction.tools.core_tools import rank_datasources

    ranked = rank_datasources(
        specs,
        question=question,
        required_columns=required_columns,
        sample_values=5,
    )
    selected_indices = {int(row.get("index") or 0) for row in ranked[:top_k]}
    selected_specs = [spec for idx, spec in enumerate(specs) if idx in selected_indices]
    score_rows = []
    selected_names = {str(spec.get("name") or spec.get("id") or "") for spec in selected_specs}
    for row in ranked:
        copied = dict(row)
        copied["selected"] = int(copied.get("index") or 0) in selected_indices
        score_rows.append(copied)
    for row in score_rows:
        row["selected"] = row["name"] in selected_names
    return selected_specs, score_rows


def _load_selection_frame(spec: Dict[str, Any]):
    from tableflow.extraction.tools.sql_tools import _load_frame

    return _load_frame(spec)


def _parse_csv(text: str) -> List[Dict[str, str]]:
    if not text.strip():
        return []
    return list(csv.DictReader(io.StringIO(text.strip())))


def _rows_to_multiset(rows: List[Dict[str, Any]], columns: List[str]) -> Counter:
    def normalize_cell(value: Any) -> str:
        if value is None:
            return ""
        if isinstance(value, float) and math.isnan(value):
            return ""
        return str(value).strip().lower()

    norm = []
    for row in rows:
        keys = columns or list(row.keys())
        norm.append(tuple(normalize_cell(row.get(k, "")) for k in keys))
    return Counter(norm)


def compare_result(generated_rows: Any, gold_csv: str, spec: Dict[str, Any]) -> Dict[str, Any]:
    try:
        result_rows = generated_rows if isinstance(generated_rows, list) else _parse_csv(str(generated_rows or ""))
        gold_rows = _parse_csv(gold_csv)
    except Exception as exc:
        return {"match": False, "detail": "parse_error", "error": str(exc)}
    if not result_rows:
        return {"match": False, "detail": "result_empty"}
    required = list(spec.get("required_columns") or [])
    result_cols = list(result_rows[0].keys())
    if required and not all(col in result_cols for col in required):
        return {
            "match": False,
            "detail": "missing_required_columns",
            "required": required,
            "got": result_cols,
        }
    if len(result_rows) != len(gold_rows):
        return {
            "match": False,
            "detail": "row_count_mismatch",
            "result_rows": len(result_rows),
            "gold_rows": len(gold_rows),
        }
    if _rows_to_multiset(result_rows, required) == _rows_to_multiset(gold_rows, required):
        return {"match": True, "detail": "exact_match"}
    return {"match": False, "detail": "partial_match"}


def evaluation_mode(use_column_mapping_hints: bool, l3_use_registry: bool) -> str:
    modes: List[str] = []
    if use_column_mapping_hints:
        modes.append("column_hint_ablation")
    if l3_use_registry:
        modes.append("l3_registry_ablation")
    return "+".join(modes) if modes else "fair"


async def run_one(
    case: Dict[str, Any],
    agent: Any,
    timeout_seconds: int,
    backend: str,
    *,
    l3_top_k: int = 0,
    use_column_mapping_hints: bool = False,
    eval_mode: str = "fair",
    semantic_judge_mode: str = "off",
) -> Dict[str, Any]:
    if backend in {"claude", "hybrid"}:
        try:
            from tableflow.core.openai_anthropic_proxy import reset_request_trace

            reset_request_trace()
        except Exception:
            pass
    specs = build_datasource_specs(
        case,
        l3_top_k=l3_top_k,
        use_column_mapping_hints=use_column_mapping_hints,
    )
    start = time.time()
    try:
        result = await asyncio.wait_for(
            _run_agent(agent, case, specs, backend),
            timeout=timeout_seconds,
        )
    except asyncio.TimeoutError:
        result = {
            "success": False,
            "last_sql": "",
            "query_result_data": None,
            "error": f"case_timeout_after_{timeout_seconds}s",
            "sql_history": [],
            "tool_call_history": [],
            "semantic_judge_history": [],
            "llm_usage_history": [],
            "llm_input_tokens": 0,
            "llm_output_tokens": 0,
            "llm_total_tokens": 0,
            "cost": 0.0,
        }
    except Exception as exc:
        result = {
            "success": False,
            "last_sql": "",
            "query_result_data": None,
            "error": str(exc),
            "sql_history": [],
            "tool_call_history": [],
            "semantic_judge_history": [],
            "llm_usage_history": [],
            "llm_input_tokens": 0,
            "llm_output_tokens": 0,
            "llm_total_tokens": 0,
            "cost": 0.0,
        }
    elapsed = time.time() - start
    request_trace: List[Dict[str, Any]] = []
    if backend in {"claude", "hybrid"}:
        try:
            from tableflow.core.openai_anthropic_proxy import drain_request_trace

            request_trace = drain_request_trace()
            for index, trace in enumerate(request_trace, start=1):
                trace["request_index"] = index
        except Exception:
            request_trace = []
    trace_input_tokens = sum(
        int(trace.get("input_tokens") or 0) for trace in request_trace
    )
    trace_output_tokens = sum(
        int(trace.get("output_tokens") or 0) for trace in request_trace
    )
    query_data = result.get("query_result_data") or {}
    comparison = compare_result(
        query_data.get("data") or [],
        case["gold_csv"],
        case.get("deliverable_spec", {}),
    )
    hybrid_metrics = result.get("hybrid_metrics") or {}
    if backend == "hybrid":
        accounting_input_tokens = trace_input_tokens + int(
            hybrid_metrics.get("fast_input_tokens") or 0
        )
        accounting_output_tokens = trace_output_tokens + int(
            hybrid_metrics.get("fast_output_tokens") or 0
        )
        model_request_count = len(request_trace) + 1
    elif backend == "claude" and request_trace:
        accounting_input_tokens = trace_input_tokens
        accounting_output_tokens = trace_output_tokens
        model_request_count = len(request_trace)
    else:
        accounting_input_tokens = int(result.get("llm_input_tokens") or 0)
        accounting_output_tokens = int(result.get("llm_output_tokens") or 0)
        model_request_count = 1
    return {
        "backend": backend,
        "evaluation_mode": eval_mode,
        "semantic_judge_mode": semantic_judge_mode,
        "resolved_tool_policy": result.get("resolved_tool_policy", ""),
        "level": case["level"],
        "case_id": case["case_id"],
        "question": case["question"],
        "datasource_source": case.get("datasource_source", "unknown"),
        "datasource_count": len(specs),
        "datasource_selection_scores": case.get("datasource_selection_scores", []),
        "gold_sql": case["gold_sql"],
        "generated_sql": result.get("last_sql", ""),
        "success": bool(result.get("success")),
        "raw_success": bool(result.get("success")),
        "sql_error": result.get("error", ""),
        "execution_time": elapsed,
        "attempts": len(result.get("sql_history") or []),
        "sql_history": result.get("sql_history") or [],
        "tool_call_history": result.get("tool_call_history") or [],
        "semantic_judge_history": result.get("semantic_judge_history") or [],
        "llm_usage_history": result.get("llm_usage_history") or [],
        "llm_request_trace": request_trace,
        "llm_input_tokens": int(result.get("llm_input_tokens") or 0),
        "llm_output_tokens": int(result.get("llm_output_tokens") or 0),
        "llm_total_tokens": int(result.get("llm_total_tokens") or 0),
        "accounting_input_tokens": accounting_input_tokens,
        "accounting_output_tokens": accounting_output_tokens,
        "accounting_total_tokens": (
            accounting_input_tokens + accounting_output_tokens
        ),
        "sdk_duration_ms": int(result.get("sdk_duration_ms") or 0),
        "sdk_num_turns": int(result.get("sdk_num_turns") or 0),
        "model_request_count": model_request_count,
        "http_error_count": sum(
            1
            for trace in request_trace
            if int(trace.get("status") or 0) != 200
        ),
        "cost": float(result.get("cost") or 0.0),
        "hybrid_escalated": (
            bool(hybrid_metrics.get("escalated")) if backend == "hybrid" else None
        ),
        "hybrid_selected_phase": (
            str(hybrid_metrics.get("selected_phase") or "")
            if backend == "hybrid"
            else ""
        ),
        "hybrid_escalation_reasons": (
            list(hybrid_metrics.get("escalation_reasons") or [])
            if backend == "hybrid"
            else []
        ),
        "hybrid_repair_rejection_reasons": (
            list(hybrid_metrics.get("repair_rejection_reasons") or [])
            if backend == "hybrid"
            else []
        ),
        "hybrid_fast_duration_ms": int(
            hybrid_metrics.get("fast_duration_ms") or 0
        ),
        "hybrid_repair_duration_ms": int(
            hybrid_metrics.get("repair_duration_ms") or 0
        ),
        "hybrid_fast_input_tokens": int(
            hybrid_metrics.get("fast_input_tokens") or 0
        ),
        "hybrid_repair_input_tokens": int(
            hybrid_metrics.get("repair_input_tokens") or 0
        ),
        "hybrid_fast_output_tokens": int(
            hybrid_metrics.get("fast_output_tokens") or 0
        ),
        "hybrid_repair_output_tokens": int(
            hybrid_metrics.get("repair_output_tokens") or 0
        ),
        "hybrid_fast_cost": float(hybrid_metrics.get("fast_cost") or 0.0),
        "hybrid_repair_cost": float(
            hybrid_metrics.get("repair_cost") or 0.0
        ),
        "repair_failure_class": str(
            result.get("repair_failure_class") or ""
        ),
        "repair_evidence_calls": int(
            result.get("repair_evidence_calls") or 0
        ),
        "repair_submission_count": int(
            result.get("repair_submission_count") or 0
        ),
        "repair_proposal_count": int(
            result.get("repair_proposal_count") or 0
        ),
        "repair_static_rejection_count": int(
            result.get("repair_static_rejection_count") or 0
        ),
        "repair_candidate_count": int(
            result.get("repair_candidate_count") or 0
        ),
        "repair_candidate_ids": list(
            result.get("repair_candidate_ids") or []
        ),
        "repair_selected_source": str(
            result.get("repair_selected_source") or "none"
        ),
        "repair_recovery_status": str(
            result.get("repair_recovery_status") or ""
        ),
        "repair_evidence_history": list(
            result.get("repair_evidence_history") or []
        ),
        "semantic_risk_level": str(
            result.get("semantic_risk_level") or ""
        ),
        "semantic_risk_score": int(
            result.get("semantic_risk_score") or 0
        ),
        "semantic_risk_signals": list(
            result.get("semantic_risk_signals") or []
        ),
        "semantic_risk_gate_triggered": bool(
            result.get("semantic_risk_gate_triggered")
        ),
        "result_match": comparison["match"],
        "match_detail": "case_timeout" if str(result.get("error", "")).startswith("case_timeout") else comparison["detail"],
        "generated_csv_preview": str((query_data.get("data") or [])[:3])[:500],
    }


def _percentile(values: Sequence[float], percentile: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(float(value) for value in values)
    rank = max(0, math.ceil(percentile * len(ordered)) - 1)
    return ordered[min(rank, len(ordered) - 1)]


def _report(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    total = len(rows)
    by_detail = Counter(str(r.get("match_detail")) for r in rows)
    task_times = [float(row.get("execution_time") or 0) for row in rows]
    by_level: Dict[str, Dict[str, Any]] = {}
    for level in LEVEL_DIRS:
        subset = [r for r in rows if r.get("level") == level]
        if not subset:
            continue
        by_level[level] = {
            "tasks": len(subset),
            "success": sum(1 for r in subset if r.get("success")),
            "exact_match": sum(1 for r in subset if r.get("result_match")),
            "avg_attempts": sum(float(r.get("attempts") or 0) for r in subset) / len(subset),
            "avg_time": sum(float(r.get("execution_time") or 0) for r in subset) / len(subset),
            "p50_time": _percentile(
                [float(r.get("execution_time") or 0) for r in subset],
                0.5,
            ),
            "p90_time": _percentile(
                [float(r.get("execution_time") or 0) for r in subset],
                0.9,
            ),
            "tokens": sum(
                int(
                    r.get("accounting_total_tokens")
                    if r.get("accounting_total_tokens") is not None
                    else r.get("llm_total_tokens")
                    or 0
                )
                for r in subset
            ),
            "cost": round(sum(float(r.get("cost") or 0) for r in subset), 8),
            "request_count": sum(len(r.get("llm_request_trace") or []) for r in subset),
            "model_request_count": sum(
                int(r.get("model_request_count") or 0) for r in subset
            ),
            "sdk_num_turns": sum(
                int(r.get("sdk_num_turns") or 0) for r in subset
            ),
            "http_error_count": sum(
                int(r.get("http_error_count") or 0) for r in subset
            ),
        }
    request_count = sum(len(r.get("llm_request_trace") or []) for r in rows)
    report = {
        "tasks": total,
        "success": sum(1 for r in rows if r.get("success")),
        "exact_match": sum(1 for r in rows if r.get("result_match")),
        "avg_time": sum(task_times) / total if total else 0.0,
        "p50_time": _percentile(task_times, 0.5),
        "p90_time": _percentile(task_times, 0.9),
        "match_details": dict(by_detail),
        "input_tokens": sum(
            int(
                r.get("accounting_input_tokens")
                if r.get("accounting_input_tokens") is not None
                else r.get("llm_input_tokens")
                or 0
            )
            for r in rows
        ),
        "output_tokens": sum(
            int(
                r.get("accounting_output_tokens")
                if r.get("accounting_output_tokens") is not None
                else r.get("llm_output_tokens")
                or 0
            )
            for r in rows
        ),
        "total_tokens": sum(
            int(
                r.get("accounting_total_tokens")
                if r.get("accounting_total_tokens") is not None
                else r.get("llm_total_tokens")
                or 0
            )
            for r in rows
        ),
        "cost": round(sum(float(r.get("cost") or 0.0) for r in rows), 8),
        "request_count": request_count,
        "model_request_count": sum(
            int(r.get("model_request_count") or 0) for r in rows
        ),
        "sdk_num_turns": sum(int(r.get("sdk_num_turns") or 0) for r in rows),
        "http_error_count": sum(
            int(r.get("http_error_count") or 0) for r in rows
        ),
        "by_level": by_level,
        "request_breakdown": _request_breakdown(rows),
        "tool_call_breakdown": _tool_call_breakdown(rows),
        "semantic_judge_breakdown": _semantic_judge_breakdown(rows),
    }
    hybrid_rows = [row for row in rows if row.get("backend") == "hybrid"]
    if hybrid_rows:
        escalated = [row for row in hybrid_rows if row.get("hybrid_escalated")]
        report["hybrid"] = {
            "escalated": len(escalated),
            "escalation_rate": len(escalated) / len(hybrid_rows),
            "selected_fast": sum(
                1
                for row in hybrid_rows
                if row.get("hybrid_selected_phase") == "fast"
            ),
            "selected_repair": sum(
                1
                for row in hybrid_rows
                if row.get("hybrid_selected_phase") == "repair"
            ),
            "selected_none": sum(
                1
                for row in hybrid_rows
                if row.get("hybrid_selected_phase") == "none"
            ),
            "avg_fast_time": sum(
                float(row.get("hybrid_fast_duration_ms") or 0)
                for row in hybrid_rows
            )
            / len(hybrid_rows)
            / 1000,
            "avg_repair_time_escalated": (
                sum(
                    float(row.get("hybrid_repair_duration_ms") or 0)
                    for row in escalated
                )
                / len(escalated)
                / 1000
                if escalated
                else 0.0
            ),
            "fast_input_tokens": sum(
                int(row.get("hybrid_fast_input_tokens") or 0)
                for row in hybrid_rows
            ),
            "repair_input_tokens": sum(
                int(row.get("hybrid_repair_input_tokens") or 0)
                for row in hybrid_rows
            ),
            "fast_cost": round(
                sum(
                    float(row.get("hybrid_fast_cost") or 0.0)
                    for row in hybrid_rows
                ),
                8,
            ),
            "repair_cost": round(
                sum(
                    float(row.get("hybrid_repair_cost") or 0.0)
                    for row in hybrid_rows
                ),
                8,
            ),
        }
    return report


def _tool_call_breakdown(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    calls = [call for row in rows for call in (row.get("tool_call_history") or [])]
    if not calls:
        return {}
    by_tool = Counter(str(call.get("tool")) for call in calls)
    error_by_tool = Counter(
        str(call.get("tool")) for call in calls if bool(call.get("is_error"))
    )
    return {
        "calls": len(calls),
        "by_tool": dict(by_tool),
        "errors_by_tool": dict(error_by_tool),
        "avg_calls_per_task": round(len(calls) / max(1, len(rows)), 2),
    }


def _semantic_judge_breakdown(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    calls = [call for row in rows for call in (row.get("semantic_judge_history") or [])]
    if not calls:
        return {}
    return {
        "calls": len(calls),
        "applied": sum(1 for call in calls if call.get("applied")),
        "errors": sum(1 for call in calls if call.get("error")),
        "input_tokens": sum(int(call.get("input_tokens") or 0) for call in calls),
        "output_tokens": sum(int(call.get("output_tokens") or 0) for call in calls),
        "cost": round(sum(float(call.get("cost") or 0.0) for call in calls), 8),
    }


def _request_breakdown(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    traces = [trace for row in rows for trace in (row.get("llm_request_trace") or [])]
    if not traces:
        return {}
    return {
        "requests": len(traces),
        "input_tokens": sum(int(t.get("input_tokens") or 0) for t in traces),
        "output_tokens": sum(int(t.get("output_tokens") or 0) for t in traces),
        "avg_input_tokens": round(
            sum(int(t.get("input_tokens") or 0) for t in traces) / len(traces), 2
        ),
        "tool_result_requests": sum(1 for t in traces if int(t.get("tool_result_count") or 0) > 0),
        "avg_system_chars": round(
            sum(int(t.get("system_chars") or 0) for t in traces) / len(traces), 2
        ),
        "avg_message_text_chars": round(
            sum(int(t.get("message_text_chars") or 0) for t in traces) / len(traces), 2
        ),
        "avg_tool_count": round(
            sum(int(t.get("anthropic_tool_count") or 0) for t in traces) / len(traces), 2
        ),
    }


async def _run_agent(agent: Any, case: Dict[str, Any], specs: List[Dict[str, Any]], backend: str) -> Dict[str, Any]:
    kwargs = {
        "question": case["question"],
        "datasource_specs": specs,
        "required_columns": case.get("deliverable_spec", {}).get("required_columns", []),
    }
    if backend == "openai":
        return await asyncio.to_thread(agent.run, **kwargs)
    kwargs["level"] = case.get("level", "")
    return await agent.run(**kwargs)


async def main_async(args: argparse.Namespace) -> None:
    settings = _load_settings(args.settings)
    if args.backend in {"claude", "hybrid"} and not _has_auth(settings):
        raise AuthError(
            "No Claude/Anthropic auth found. Provide ANTHROPIC_AUTH_TOKEN, "
            "ANTHROPIC_API_KEY, TABLEFLOW_CLAUDE_AUTH_TOKEN, or --settings with auth."
        )
    if args.backend in {"openai", "hybrid"} and (
        not args.openai_api_base or not args.openai_api_key
    ):
        raise AuthError(
            "OpenAI-compatible fast path requires --openai-api-base and "
            "--openai-api-key (or OPENAI/EVAL environment variables)."
        )
    extra_env: Dict[str, str] = {}
    settings_path = args.settings
    cfg = ExtractionConfig(
        model_name=args.model,
        base_savedir=args.results_root,
        settings_path=settings_path,
        max_turns=args.max_turns,
        extra_env=extra_env,
        cost_model_name=args.model,
        inline_schema=not args.legacy_schema_tool,
        compact_schema=not args.full_schema,
        enable_schema_tool=bool(args.legacy_schema_tool),
        preview_rows=args.preview_rows,
        sample_values=args.sample_values,
        structured_output=bool(args.structured_output),
        tool_policy=args.tool_policy,
        semantic_judge_mode=args.semantic_judge,
        semantic_judge_api_base=args.openai_api_base if args.semantic_judge == "llm" else None,
        semantic_judge_api_key=args.openai_api_key if args.semantic_judge == "llm" else None,
        semantic_judge_model=args.openai_target_model,
    )
    if args.backend == "openai":
        agent = OpenAISQLAgent(
            cfg,
            api_base=args.openai_api_base,
            api_key=args.openai_api_key,
            validate_result_repair=args.validate_result_repair,
        )
    elif args.backend == "hybrid":
        agent = HybridSQLAgent(
            cfg,
            api_base=args.openai_api_base,
            api_key=args.openai_api_key,
            fast_model_name=(
                args.hybrid_fast_model or args.openai_target_model
            ),
            repair_tool_policy=args.hybrid_repair_policy,
        )
    else:
        agent = ClaudeSQLAgent(cfg)
    await _run_all(args, agent, settings)


async def _run_all(
    args: argparse.Namespace,
    agent: Any,
    settings: Dict[str, Any],
) -> None:
    bench_root = Path(args.bench_root)
    cases = sorted(p for p in bench_root.iterdir() if p.is_dir() and not p.name.startswith("_"))
    if args.case_offset:
        cases = cases[args.case_offset :]
    if args.limit:
        cases = cases[: args.limit]
    levels = [x.strip() for x in args.levels.split(",") if x.strip()]
    out_dir = Path(args.results_root) / args.run_name
    out_dir.mkdir(parents=True, exist_ok=True)
    all_rows: List[Dict[str, Any]] = []
    eval_mode = evaluation_mode(
        use_column_mapping_hints=bool(args.use_column_mapping_hints),
        l3_use_registry=bool(args.l3_use_registry),
    )

    for level in levels:
        level_rows: List[Dict[str, Any]] = []
        path = out_dir / f"{level}_results.json"
        for case_dir in cases:
            case_path = case_dir / "variants" / args.variant
            if not case_path.exists():
                continue
            case = load_case(case_path, level)
            if level == "l3" and args.l3_use_registry:
                case["manifest_dirty_path"] = str(
                    (case_path / "universe_b" / "manifest_dirty.json").resolve()
                )
                case["use_manifest_registry"] = True
            row = await run_one(
                case,
                agent,
                args.case_timeout,
                args.backend,
                l3_top_k=args.l3_top_k,
                use_column_mapping_hints=args.use_column_mapping_hints,
                eval_mode=eval_mode,
                semantic_judge_mode=args.semantic_judge,
            )
            level_rows.append(row)
            all_rows.append(row)
            print(
                f"{level} {case['case_id']} success={row['success']} "
                f"match={row['match_detail']} tokens={row['llm_total_tokens']} "
                f"cost={row['cost']}"
            )
            if args.case_delay > 0:
                await asyncio.sleep(args.case_delay)
        path.write_text(json.dumps(level_rows, ensure_ascii=False, indent=2, default=str), encoding="utf-8")

    summary = {"summary": _report(all_rows), "results": all_rows}
    summary["model"] = {
        "requested": args.model,
        "sdk_model": _sdk_model_for_report(args.model, settings),
        "backend": args.backend,
        "claude_openai_proxy": False,
        "openai_target_model": (
            args.openai_target_model
            if args.backend in {"openai", "hybrid"}
            else ""
        ),
        "hybrid_fast_model": (
            (args.hybrid_fast_model or args.openai_target_model)
            if args.backend == "hybrid"
            else ""
        ),
        "hybrid_repair_policy": (
            args.hybrid_repair_policy if args.backend == "hybrid" else ""
        ),
        "validate_result_repair": bool(args.validate_result_repair),
        "l3_top_k": int(args.l3_top_k),
        "l3_use_registry": bool(args.l3_use_registry),
        "use_column_mapping_hints": bool(args.use_column_mapping_hints),
        "evaluation_mode": eval_mode,
        "inline_schema": bool(getattr(agent.config, "inline_schema", False)),
        "compact_schema": bool(getattr(agent.config, "compact_schema", False)),
        "enable_schema_tool": bool(getattr(agent.config, "enable_schema_tool", False)),
        "structured_output": bool(getattr(agent.config, "structured_output", False)),
        "tool_policy": str(getattr(agent.config, "tool_policy", "")),
        "semantic_judge_mode": str(getattr(agent.config, "semantic_judge_mode", "off")),
        "case_delay": float(args.case_delay),
        "case_offset": int(args.case_offset),
    }
    (out_dir / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2, default=str),
        encoding="utf-8",
    )
    print(json.dumps(summary["summary"], ensure_ascii=False, indent=2))


def main() -> None:
    parser = argparse.ArgumentParser(description="Run HDR-Bench extraction SDK eval")
    parser.add_argument("--preflight-only", action="store_true", help="Validate local resources without API calls.")
    parser.add_argument("--bench-root", default="data/hdrbench_full150_v1")
    parser.add_argument("--results-root", default="./HDRBench-Exp-Results/extraction_sdk")
    parser.add_argument("--run-name", default="gpt41_sdk_probe")
    parser.add_argument("--model", default=os.environ.get("EXTRACTION_SDK_MODEL", "gpt-4.1"))
    parser.add_argument("--settings", default=os.environ.get("EXTRACTION_SDK_SETTINGS", "_claude_settings.local.json"))
    parser.add_argument("--levels", default="l0,l1,l2,l3")
    parser.add_argument("--variant", default="A")
    parser.add_argument("--limit", type=int, default=25)
    parser.add_argument("--case-offset", type=int, default=0)
    parser.add_argument("--max-turns", type=int, default=7)
    parser.add_argument("--case-timeout", type=int, default=120)
    parser.add_argument("--case-delay", type=float, default=0.0)
    parser.add_argument(
        "--backend",
        choices=["claude", "openai", "hybrid"],
        default="claude",
    )
    parser.add_argument("--openai-api-base", default=os.environ.get("OPENAI_API_BASE") or os.environ.get("EVAL_API_BASE"))
    parser.add_argument("--openai-api-key", default=os.environ.get("OPENAI_API_KEY") or os.environ.get("EVAL_API_KEY"))
    parser.add_argument("--openai-target-model", default=os.environ.get("EXTRACTION_OPENAI_TARGET_MODEL", "gpt-4.1"))
    parser.add_argument(
        "--hybrid-fast-model",
        default=os.environ.get("EXTRACTION_HYBRID_FAST_MODEL"),
        help="Direct OpenAI-compatible model for the one-attempt hybrid fast path.",
    )
    parser.add_argument(
        "--hybrid-repair-policy",
        choices=[
            "baseline",
            "capability_aggregated",
            "plancheck_only",
            "plancheck_semantic",
            "plancheck",
        ],
        default=os.environ.get(
            "EXTRACTION_HYBRID_REPAIR_POLICY",
            "capability_aggregated",
        ),
        help="Claude SDK tool policy used only after the fast result is rejected.",
    )
    parser.add_argument("--validate-result-repair", action="store_true")
    parser.add_argument("--l3-top-k", type=int, default=0)
    parser.add_argument("--l3-use-registry", action="store_true")
    parser.add_argument("--use-column-mapping-hints", action="store_true")
    parser.add_argument("--legacy-schema-tool", action="store_true")
    parser.add_argument("--full-schema", action="store_true")
    parser.add_argument("--preview-rows", type=int, default=3)
    parser.add_argument("--sample-values", type=int, default=2)
    parser.add_argument("--structured-output", action="store_true")
    parser.add_argument("--no-structured-output", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument(
        "--tool-policy",
        choices=[
            "baseline",
            "latency_fast",
            "latency_adaptive",
            "capability_aggregated",
            "semantic",
            "predicate",
            "ranker",
            "coverage",
            "diagnosis",
            "plancheck_only",
            "plancheck_semantic",
            "plancheck_l3_setplanner",
            "plancheck",
            "plancheck_fastpath",
            "combined",
            "all",
        ],
        default="baseline",
    )
    parser.add_argument("--semantic-judge", choices=["off", "llm"], default="off")
    args = parser.parse_args()
    if args.preflight_only:
        print(json.dumps(preflight(args), indent=2))
        return
    try:
        asyncio.run(main_async(args))
    except AuthError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise SystemExit(2) from None


if __name__ == "__main__":
    main()
