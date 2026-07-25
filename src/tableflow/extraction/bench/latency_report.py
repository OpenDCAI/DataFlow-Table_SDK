"""Export per-task, model-request, and tool-handler timing CSVs."""

from __future__ import annotations

import argparse
import csv
import json
from pathlib import Path
from typing import Any, Dict, Iterable, List

from .cost_report import load_rows


def _write_csv(path: Path, fieldnames: List[str], rows: Iterable[Dict[str, Any]]) -> None:
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def export_latency_report(run_dir: Path) -> Dict[str, Any]:
    rows = load_rows(str(run_dir))
    task_rows: List[Dict[str, Any]] = []
    request_rows: List[Dict[str, Any]] = []
    tool_rows: List[Dict[str, Any]] = []

    for row in rows:
        identity = {
            "level": row.get("level", ""),
            "case_id": row.get("case_id", ""),
        }
        requests = list(row.get("llm_request_trace") or [])
        tools = list(row.get("tool_call_history") or [])
        task_rows.append(
            {
                **identity,
                "result_match": bool(row.get("result_match")),
                "match_detail": row.get("match_detail", ""),
                "execution_time_s": round(float(row.get("execution_time") or 0), 3),
                "attempts": int(row.get("attempts") or 0),
                "model_request_count": len(requests),
                "tool_call_count": len(tools),
                "resolved_tool_policy": row.get("resolved_tool_policy", ""),
                "input_tokens": int(row.get("llm_input_tokens") or 0),
                "output_tokens": int(row.get("llm_output_tokens") or 0),
                "cost": float(row.get("cost") or 0),
            }
        )
        for request in requests:
            request_rows.append(
                {
                    **identity,
                    "request_index": request.get("request_index", ""),
                    "started_at": request.get("started_at", ""),
                    "duration_ms": request.get("duration_ms", ""),
                    "status": request.get("status", ""),
                    "model": request.get("model", ""),
                    "message_count": request.get("message_count", ""),
                    "tool_count": request.get("tool_count", ""),
                    "tool_result_count": request.get("tool_result_count", ""),
                    "request_chars": request.get("request_chars", ""),
                    "input_tokens": request.get("input_tokens", ""),
                    "output_tokens": request.get("output_tokens", ""),
                    "finish_reason": request.get("finish_reason", ""),
                    "error_type": request.get("error_type", ""),
                }
            )
        for index, tool in enumerate(tools, start=1):
            tool_rows.append(
                {
                    **identity,
                    "tool_index": index,
                    "tool": tool.get("tool", ""),
                    "handler_started_at": tool.get("handler_started_at", ""),
                    "handler_duration_ms": tool.get("handler_duration_ms", ""),
                    "is_error": bool(tool.get("is_error")),
                    "error_type": tool.get("error_type", ""),
                }
            )

    _write_csv(
        run_dir / "task_timing.csv",
        [
            "level", "case_id", "result_match", "match_detail", "execution_time_s",
            "attempts", "model_request_count", "tool_call_count", "resolved_tool_policy",
            "input_tokens", "output_tokens", "cost",
        ],
        task_rows,
    )
    _write_csv(
        run_dir / "request_timeline.csv",
        [
            "level", "case_id", "request_index", "started_at", "duration_ms", "status",
            "model", "message_count", "tool_count", "tool_result_count", "request_chars",
            "input_tokens", "output_tokens", "finish_reason", "error_type",
        ],
        request_rows,
    )
    _write_csv(
        run_dir / "tool_timeline.csv",
        [
            "level", "case_id", "tool_index", "tool", "handler_started_at",
            "handler_duration_ms", "is_error", "error_type",
        ],
        tool_rows,
    )
    summary = {
        "tasks": len(task_rows),
        "model_requests": len(request_rows),
        "tool_calls": len(tool_rows),
        "average_task_seconds": round(
            sum(float(row["execution_time_s"]) for row in task_rows) / max(1, len(task_rows)),
            3,
        ),
    }
    (run_dir / "latency_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Export extraction latency timelines")
    parser.add_argument("--run-dir", required=True)
    args = parser.parse_args()
    summary = export_latency_report(Path(args.run_dir))
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
