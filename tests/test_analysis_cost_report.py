from tableflow.analysis.bench.cost_report import aggregate


def test_cost_report_aggregates_routes_phases_and_tools() -> None:
    summary = aggregate(
        [
            {
                "duration_ms": 1000,
                "ttft_ms": 100,
                "tool_call_count": 2,
                "route": {"mode": "direct"},
                "phase_timings": {"agent_ms": 900},
                "tool_metrics": [
                    {"name": "describe_table", "duration_ms": 120},
                ],
            },
            {
                "duration_ms": 3000,
                "ttft_ms": 300,
                "tool_call_count": 4,
                "route": {"mode": "direct"},
                "phase_timings": {"agent_ms": 2700},
                "tool_metrics": [
                    {"name": "describe_table", "duration_ms": 240},
                ],
            },
        ]
    )

    assert summary["route_breakdown"]["direct"]["runs"] == 2
    assert summary["route_breakdown"]["direct"]["avg_tool_calls"] == 3.0
    assert summary["phase_average_ms"]["agent_ms"] == 1800.0
    assert summary["tool_latency"]["describe_table"]["max_ms"] == 240
