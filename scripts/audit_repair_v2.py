"""Audit Repair v2 preprocessing against historical Hybrid failures.

This script does not call a model or score against gold results. It rebuilds
the datasource view used by each historical case, then measures deterministic
repair coverage, compact packet size, and evidence-tool runtime.
"""

from __future__ import annotations

import argparse
import json
import statistics
import time
from collections import Counter
from pathlib import Path
from typing import Any, Dict, Iterable, List

from tableflow.extraction.bench.run_hdrbench import (
    LEVEL_DIRS,
    build_datasource_specs,
)
from tableflow.extraction.config import ExtractionConfig
from tableflow.extraction.tools.repair_tools import RepairToolContext


DEFAULT_RESULT_FILES = [
    (
        "HDRBench-Exp-Results/extraction_sdk/"
        "glm_flash_hybrid_production_100x4_20260724/l0_results.json"
    ),
    (
        "HDRBench-Exp-Results/extraction_sdk/"
        "glm_flash_hybrid_production_100x4_20260724/l1_results.json"
    ),
    (
        "HDRBench-Exp-Results/extraction_sdk/"
        "glm_flash_hybrid_production_100x4_20260724/l2_results.json"
    ),
    (
        "HDRBench-Exp-Results/extraction_sdk/"
        "glm_flash_hybrid_production_l3_100_retry_20260725/l3_results.json"
    ),
]


def _percentile(values: List[float], percentile: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = round((len(ordered) - 1) * percentile)
    return float(ordered[index])


def _tool_payload(response: Dict[str, Any]) -> Dict[str, Any]:
    try:
        return json.loads(response["content"][0]["text"])
    except Exception:
        return {}


def _historical_fast_result(row: Dict[str, Any]) -> Dict[str, Any]:
    history = list(row.get("sql_history") or [])
    direct = next(
        (
            item
            for item in history
            if isinstance(item, dict)
            and item.get("hybrid_phase") == "fast"
        ),
        history[0] if history else {},
    )
    preview = list(direct.get("preview") or [])
    return {
        "success": bool(direct.get("success")),
        "last_sql": str(
            direct.get("sql") or row.get("generated_sql") or ""
        ),
        "error": str(direct.get("error") or row.get("sql_error") or ""),
        "query_result_data": (
            {
                "columns": list(direct.get("columns") or []),
                "row_count": int(direct.get("row_count") or 0),
                "data": preview,
            }
            if direct.get("success")
            else None
        ),
        "generation_plan": {},
        "sql_history": [direct] if direct else [],
    }


def _case_input(
    benchmark_root: Path,
    row: Dict[str, Any],
) -> tuple[List[Dict[str, Any]], List[str]]:
    level = str(row["level"])
    case_path = (
        benchmark_root
        / str(row["case_id"])
        / "variants"
        / "A"
    )
    public_manifest = json.loads(
        (case_path / "manifest_public.json").read_text(encoding="utf-8")
    )
    deliverable_spec = dict(
        public_manifest.get("deliverable_spec") or {}
    )
    case = {
        "case_id": str(row["case_id"]),
        "level": level,
        "question": str(row.get("question") or ""),
        "data_dir": str((case_path / LEVEL_DIRS[level]).resolve()),
        "deliverable_spec": deliverable_spec,
    }
    if level in {"l1", "l2"}:
        case["manifest_dirty_path"] = str(
            (case_path / "universe_b" / "manifest_dirty.json").resolve()
        )
    specs = build_datasource_specs(
        case,
        l3_top_k=0,
        use_column_mapping_hints=False,
    )
    return specs, list(deliverable_spec.get("required_columns") or [])


def _run_evidence_probe(context: RepairToolContext) -> Dict[str, Any]:
    failure_class = context.packet.failure_class
    sql = context.packet.normalized_sql or context.packet.previous_sql
    if failure_class == "empty_result":
        return _tool_payload(context.explain_empty_result(sql))
    if failure_class in {
        "syntax_or_binding",
        "missing_output_contract",
        "ambiguous_column_binding",
        "column_provider_mismatch",
    }:
        return _tool_payload(context.repair_bindings())
    if failure_class == "weak_join_path":
        return _tool_payload(context.repair_join_path())
    if failure_class == "type_mismatch":
        return _tool_payload(context.repair_type_mismatch())
    if failure_class in {
        "aggregation_or_order",
        "high_semantic_risk",
    }:
        return _tool_payload(context.build_semantic_repair_plan())
    return {"success": True, "skipped": True}


def audit(
    result_files: Iterable[Path],
    benchmark_root: Path,
) -> Dict[str, Any]:
    historical_rows: List[Dict[str, Any]] = []
    for path in result_files:
        historical_rows.extend(
            json.loads(path.read_text(encoding="utf-8"))
        )
    repair_rows = [
        row
        for row in historical_rows
        if bool(row.get("hybrid_escalated"))
    ]
    details: List[Dict[str, Any]] = []
    for index, row in enumerate(repair_rows, start=1):
        started = time.perf_counter()
        specs, required = _case_input(benchmark_root, row)
        context = RepairToolContext(
            question=str(row.get("question") or ""),
            datasource_specs=specs,
            required_columns=required,
            fast_result=_historical_fast_result(row),
            escalation_reasons=list(
                row.get("hybrid_escalation_reasons") or []
            ),
            config=ExtractionConfig(
                repair_mode="evidence_v2",
                repair_max_evidence_calls=1,
                repair_max_submissions=2,
            ),
        )
        packet_ms = (time.perf_counter() - started) * 1000
        packet_json = json.dumps(
            context.packet.payload(),
            ensure_ascii=False,
            default=str,
            separators=(",", ":"),
        )
        mechanical_started = time.perf_counter()
        mechanical_result = context.try_mechanical_repair()
        mechanical_ms = (time.perf_counter() - mechanical_started) * 1000
        evidence_result: Dict[str, Any] = {}
        evidence_ms = 0.0
        evidence_tool = ""
        if not mechanical_result:
            evidence_tool = next(
                (
                    tool
                    for tool in context.allowed_tools
                    if tool not in {"submit_candidate", "submit_repair"}
                ),
                "",
            )
            evidence_started = time.perf_counter()
            evidence_result = _run_evidence_probe(context)
            evidence_ms = (time.perf_counter() - evidence_started) * 1000
        details.append(
            {
                "index": index,
                "case_id": str(row.get("case_id") or ""),
                "level": str(row.get("level") or ""),
                "failure_class": context.packet.failure_class,
                "datasource_count": len(specs),
                "packet_chars": len(packet_json),
                "packet_build_ms": round(packet_ms, 3),
                "mechanical_eligible": bool(
                    context.packet.mechanical_changes
                ),
                "mechanical_recovered": bool(
                    mechanical_result
                    and mechanical_result.get("success")
                ),
                "mechanical_ms": round(mechanical_ms, 3),
                "evidence_tool": evidence_tool,
                "evidence_executed": bool(evidence_tool),
                "evidence_success": bool(
                    evidence_result.get("success")
                ),
                "evidence_ms": round(evidence_ms, 3),
                "candidate_count": len(context.repair_candidates),
                "candidate_ids": sorted(context.repair_candidates),
            }
        )

    packet_sizes = [float(row["packet_chars"]) for row in details]
    packet_times = [float(row["packet_build_ms"]) for row in details]
    evidence_times = [
        float(row["evidence_ms"])
        for row in details
        if row["evidence_tool"]
    ]
    mechanical_times = [
        float(row["mechanical_ms"])
        for row in details
        if row["mechanical_eligible"]
    ]
    return {
        "audit_scope": {
            "historical_tasks": len(historical_rows),
            "historical_repair_tasks": len(repair_rows),
            "model_calls": 0,
            "gold_used": False,
            "column_mapping_hints_used": False,
        },
        "failure_classes": dict(
            Counter(row["failure_class"] for row in details)
        ),
        "mechanical_repair": {
            "eligible": sum(
                bool(row["mechanical_eligible"]) for row in details
            ),
            "recovered": sum(
                bool(row["mechanical_recovered"]) for row in details
            ),
            "avg_ms": round(
                statistics.fmean(mechanical_times)
                if mechanical_times
                else 0.0,
                3,
            ),
        },
        "repair_packet": {
            "avg_chars": round(
                statistics.fmean(packet_sizes) if packet_sizes else 0.0,
                1,
            ),
            "p50_chars": round(_percentile(packet_sizes, 0.5), 1),
            "p90_chars": round(_percentile(packet_sizes, 0.9), 1),
            "max_chars": round(max(packet_sizes) if packet_sizes else 0.0, 1),
            "avg_build_ms": round(
                statistics.fmean(packet_times) if packet_times else 0.0,
                3,
            ),
        },
        "evidence_probe": {
            "tasks": len(evidence_times),
            "successful": sum(
                bool(row["evidence_success"])
                for row in details
                if row["evidence_tool"]
            ),
            "tasks_with_candidate": sum(
                bool(row["candidate_count"]) for row in details
            ),
            "candidate_count": sum(
                int(row["candidate_count"]) for row in details
            ),
            "avg_ms": round(
                statistics.fmean(evidence_times)
                if evidence_times
                else 0.0,
                3,
            ),
            "p90_ms": round(_percentile(evidence_times, 0.9), 3),
        },
        "by_level": {
            level: {
                "tasks": sum(row["level"] == level for row in details),
                "mechanical_recovered": sum(
                    row["level"] == level
                    and bool(row["mechanical_recovered"])
                    for row in details
                ),
            }
            for level in ("l0", "l1", "l2", "l3")
        },
        "details": details,
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--benchmark-root",
        type=Path,
        default=Path(
            r"D:\projects\Dataflow-Table\Dataflow-Table"
            r"\hdrbench_full150_v1"
        ),
    )
    parser.add_argument(
        "--result-file",
        action="append",
        type=Path,
        dest="result_files",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("docs/repair_v2_offline_audit.json"),
    )
    args = parser.parse_args()
    result_files = args.result_files or [
        Path(path) for path in DEFAULT_RESULT_FILES
    ]
    report = audit(result_files, args.benchmark_root)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(report, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(
        json.dumps(
            {key: value for key, value in report.items() if key != "details"},
            ensure_ascii=False,
            indent=2,
        )
    )
    print(f"Saved: {args.output}")


if __name__ == "__main__":
    main()
