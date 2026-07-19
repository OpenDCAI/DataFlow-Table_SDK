from __future__ import annotations

import json
from pathlib import Path

from processing_sdk_cc.internal.bench.compare_improvement_cycles import (
    RunSpec,
    build_comparison,
    load_run,
    render_markdown,
    write_comparison,
)


def _row(
    dataset: str,
    task_id: str,
    *,
    offline_success: bool,
    runtime_accepted: bool | None = None,
    runtime_success: bool | None = None,
    scored_task: bool = True,
    evaluation_status: str = "scored",
    source: str = "offline_gold_exact_scorer",
    metric_scope: str = "Gold exact",
) -> dict:
    row: dict[str, object] = {
        "dataset": dataset,
        "task_id": task_id,
        "offline_success": offline_success,
        "scored_task": scored_task,
        "evaluation_status": evaluation_status,
        "benchmark_report": {
            "source": source,
            "metric_scope": metric_scope,
            "scored": scored_task,
            "success": offline_success,
            "score": 1.0 if offline_success else 0.0,
        },
    }
    if runtime_accepted is not None:
        row["runtime_accepted"] = runtime_accepted
    if runtime_success is not None:
        row["runtime_success"] = runtime_success
    if runtime_accepted is None and runtime_success is None:
        row["output_selection"] = {"runtime_accepted": bool(offline_success)}
    return row


def _summary(root: Path, dataset: str, rows: list[dict]) -> Path:
    path = root / dataset / "summary.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"dataset": dataset, "rows": rows}), encoding="utf-8")
    return path


def test_compares_multiple_datasets_and_tracks_runtime_independently(tmp_path: Path) -> None:
    before = tmp_path / "before"
    after = tmp_path / "after"

    _summary(
        before,
        "ritbench",
        [
            _row("ritbench", "T001", offline_success=True, runtime_accepted=True),
            _row("ritbench", "T002", offline_success=False, runtime_accepted=True),
            _row("ritbench", "T003", offline_success=True, runtime_accepted=False),
            _row("ritbench", "T004", offline_success=False, runtime_accepted=False),
        ],
    )
    _summary(
        after,
        "ritbench",
        [
            _row("ritbench", "T001", offline_success=True, runtime_accepted=False),
            _row("ritbench", "T002", offline_success=True, runtime_accepted=False),
            _row("ritbench", "T003", offline_success=False, runtime_accepted=True),
            _row("ritbench", "T004", offline_success=False, runtime_accepted=True),
        ],
    )
    _summary(before, "finch", [_row("finch", "F001", offline_success=False, runtime_accepted=True)])
    _summary(after, "finch", [_row("finch", "F001", offline_success=True, runtime_accepted=False)])

    comparison = build_comparison([RunSpec("before", before), RunSpec("after", after)])["baseline_to_latest"]
    rit = comparison["datasets"]["ritbench"]
    overall = comparison["overall"]

    assert rit["transitions"]["C->C"] == 1
    assert rit["transitions"]["W->C"] == 1
    assert rit["transitions"]["C->W"] == 1
    assert rit["transitions"]["W->W"] == 1
    assert overall["transitions"]["W->C"] == 2
    assert overall["transitions"]["C->W"] == 1
    assert overall["net_change"] == 1
    assert {item["task_id"] for item in overall["regression_tasks"]} == {"T003"}
    assert {item["task_id"] for item in overall["improvement_tasks"]} == {"T002", "F001"}
    assert comparison["overall"]["runtime_accept_transitions"]["accepted->rejected"] == 3
    assert comparison["overall"]["runtime_accept_transitions"]["rejected->accepted"] == 2
    # T002 improves in Gold exact even if runtime regressed.
    t002 = next(item for item in overall["improvement_tasks"] if item["task_id"] == "T002")
    assert t002["before_runtime_accept"] == "accepted"
    assert t002["after_runtime_accept"] == "rejected"


def test_infrastructure_and_unscored_are_partitioned(tmp_path: Path) -> None:
    before = tmp_path / "before"
    after = tmp_path / "after"

    _summary(
        before,
        "ritbench",
        [
            _row("ritbench", "T001", offline_success=False, scored_task=False, evaluation_status="unresolved_timeout"),
            _row("ritbench", "T002", offline_success=True, scored_task=False, evaluation_status="unscored_no_deterministic_oracle"),
            _row("ritbench", "T003", offline_success=True, metric_scope="workbook validity only"),
            _row("ritbench", "T004", offline_success=False, runtime_success=False),
        ],
    )
    _summary(
        after,
        "ritbench",
        [
            _row("ritbench", "T001", offline_success=True, scored_task=False),
            _row("ritbench", "T002", offline_success=False, scored_task=False),
            _row("ritbench", "T003", offline_success=True),
            _row("ritbench", "T004", offline_success=False, runtime_success=True),
        ],
    )

    comparison = build_comparison([RunSpec("before", before), RunSpec("after", after)])["baseline_to_latest"]

    assert comparison["overall"]["comparable_gold_exact_count"] == 1
    assert comparison["overall"]["transitions"]["W->W"] == 1
    assert comparison["overall"]["infrastructure_unresolved_count"] == 1
    assert comparison["overall"]["unscored_count"] == 2


def test_trajectory_rows_are_discovered_when_summary_missing(tmp_path: Path) -> None:
    trajectory = tmp_path / "trajectory"
    for task_id, offline_success in (("T001", True), ("T002", False)):
        path = trajectory / "ritbench" / task_id / "benchmark_smoke_row.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "dataset": "ritbench",
                    "task_id": task_id,
                    "offline_success": offline_success,
                    "scored_task": True,
                    "evaluation_status": "scored",
                    "benchmark_report": {"source": "offline_gold_exact", "success": offline_success, "scored": True},
                }
            ),
            encoding="utf-8",
        )

    loaded = load_run(RunSpec("trajectory", trajectory))
    assert loaded["offline_gold_exact"] == {
        "correct": 1,
        "wrong": 1,
        "infrastructure_unresolved": 0,
        "unscored": 0,
    }


def test_three_runs_emit_adjacent_and_baseline_reports(tmp_path: Path) -> None:
    cycles = [tmp_path / name for name in ("v1", "v2", "v3")]
    _summary(cycles[0], "ritbench", [_row("ritbench", "T001", offline_success=False)])
    _summary(cycles[1], "ritbench", [_row("ritbench", "T001", offline_success=True)])
    _summary(cycles[2], "ritbench", [_row("ritbench", "T001", offline_success=False)])

    report = build_comparison([RunSpec(cycle.name, cycle) for cycle in cycles])
    assert len(report["adjacent_comparisons"]) == 2
    assert report["adjacent_comparisons"][0]["overall"]["transitions"]["W->C"] == 1
    assert report["adjacent_comparisons"][1]["overall"]["transitions"]["C->W"] == 1
    assert report["baseline_to_latest"]["overall"]["transitions"]["W->W"] == 1


def test_missing_tasks_are_listed_with_statuses(tmp_path: Path) -> None:
    before = tmp_path / "before"
    after = tmp_path / "after"
    _summary(before, "ritbench", [_row("ritbench", "T001", offline_success=True), _row("ritbench", "T002", offline_success=False)])
    _summary(after, "ritbench", [_row("ritbench", "T002", offline_success=False), _row("ritbench", "T003", offline_success=True)])

    comparison = build_comparison([RunSpec("before", before), RunSpec("after", after)])
    overall = comparison["baseline_to_latest"]["overall"]

    assert overall["missing_count"] == 2
    assert overall["transitions"]["W->C"] == 0
    assert overall["transitions"]["W->W"] == 1
    assert {item["task_id"] for item in overall["missing_tasks"]} == {"T001", "T003"}


def test_writes_json_and_markdown_with_regression_and_net_change(tmp_path: Path) -> None:
    before = tmp_path / "before"
    after = tmp_path / "after"
    _summary(before, "ritbench", [_row("ritbench", "T009", offline_success=True)])
    _summary(after, "ritbench", [_row("ritbench", "T009", offline_success=False)])

    report = build_comparison([RunSpec("base", before), RunSpec("candidate", after)])
    json_path, markdown_path = write_comparison(report, output_dir=tmp_path / "report")
    markdown = markdown_path.read_text(encoding="utf-8")

    assert json.loads(json_path.read_text(encoding="utf-8"))["schema_version"] == "processing_sdk_cc.internal.improvement_cycle_comparison.v1"
    assert "Net change" in markdown
    assert "Runtime acceptance transitions" in markdown
    assert "Regression tasks (1)" in markdown
    assert "`ritbench/T009`" in markdown
    assert render_markdown(report) == markdown
    assert (
        report["baseline_to_latest"]["overall"]["net_change"] == -1
        and report["baseline_to_latest"]["overall"]["transitions"]["C->W"] == 1
    )


def test_first_attempt_policy_does_not_count_retry_recovery_as_one_shot(tmp_path: Path) -> None:
    root = tmp_path / "retried"
    row = _row("ritbench", "T001", offline_success=True, runtime_success=True)
    row["retry_history"] = [
        {
            "attempt": 1,
            "offline_success": False,
            "offline_score": 0.0,
            "scored_task": True,
            "evaluation_status": "scored",
            "runtime_success": False,
        },
        {
            "attempt": 2,
            "offline_success": True,
            "offline_score": 1.0,
            "scored_task": True,
            "evaluation_status": "scored",
            "runtime_success": True,
        },
    ]
    _summary(root, "ritbench", [row])

    selected = load_run(RunSpec("selected", root))
    first = load_run(RunSpec("first", root, attempt_policy="first"))

    assert selected["offline_gold_exact"]["correct"] == 1
    assert first["offline_gold_exact"]["wrong"] == 1
    assert first["runtime_accept"]["rejected"] == 1
