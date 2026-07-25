import csv
import json

from tableflow.extraction.bench.latency_report import export_latency_report


def test_latency_report_exports_task_request_and_tool_timelines(tmp_path):
    payload = [
        {
            "level": "l0",
            "case_id": "case-1",
            "result_match": True,
            "match_detail": "exact_match",
            "execution_time": 3.25,
            "attempts": 1,
            "resolved_tool_policy": "latency_fast",
            "llm_input_tokens": 100,
            "llm_output_tokens": 10,
            "cost": 0,
            "llm_request_trace": [
                {"request_index": 1, "duration_ms": 3000, "status": 200}
            ],
            "tool_call_history": [
                {"tool": "execute_sql", "handler_duration_ms": 25, "is_error": False}
            ],
        }
    ]
    (tmp_path / "l0_results.json").write_text(json.dumps(payload), encoding="utf-8")

    summary = export_latency_report(tmp_path)

    assert summary == {
        "tasks": 1,
        "model_requests": 1,
        "tool_calls": 1,
        "average_task_seconds": 3.25,
    }
    with (tmp_path / "task_timing.csv").open(encoding="utf-8-sig", newline="") as handle:
        task = next(csv.DictReader(handle))
    assert task["resolved_tool_policy"] == "latency_fast"
    assert task["model_request_count"] == "1"
    assert (tmp_path / "request_timeline.csv").exists()
    assert (tmp_path / "tool_timeline.csv").exists()
