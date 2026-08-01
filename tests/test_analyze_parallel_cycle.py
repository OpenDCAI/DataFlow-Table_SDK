from __future__ import annotations

import json
from pathlib import Path

from processing_sdk_cc.internal.bench.analyze_parallel_cycle import (
    CORRECT,
    INFRA_PROVIDER,
    INFRA_TIMEOUT,
    SEMANTIC_WRONG,
    RunSpec,
    analyze_manifest,
    build_report,
    load_run,
    main,
)


def _row(
    task_id: str,
    *,
    exact: bool | None,
    dataset: str = "ritbench",
    evaluation_status: str = "scored",
    runtime_accepted: bool | None = None,
    task_objective: str = "Join two public tables, aggregate rows, and write gt.csv.",
    report_extra: dict | None = None,
    runtime_result: dict | None = None,
) -> dict:
    report = {
        "source": "offline_benchmark_scorer",
        "scored": exact is not None,
    }
    if exact is not None:
        report["success"] = exact
    report.update(report_extra or {})
    row = {
        "dataset": dataset,
        "task_id": task_id,
        "task_objective": task_objective,
        "public_task": {"task_objective": task_objective},
        "scored_task": exact is not None,
        "evaluation_status": evaluation_status,
        "offline_success": exact,
        "offline_score": 1.0 if exact else 0.0,
        "benchmark_report": report,
    }
    if runtime_accepted is not None:
        row["runtime_accepted"] = runtime_accepted
        row["output_selection"] = {"runtime_accepted": runtime_accepted}
    if runtime_result is not None:
        row["runtime_result"] = runtime_result
    return row


def _write_summary(root: Path, rows: list[dict], *, dataset: str = "ritbench") -> Path:
    path = root / dataset / "summary.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"dataset": dataset, "rows": rows}), encoding="utf-8")
    return path


def test_exact_gold_is_only_correctness_and_emits_all_four_transitions(tmp_path: Path) -> None:
    baseline = tmp_path / "baseline"
    candidate = tmp_path / "candidate"
    _write_summary(
        baseline,
        [
            _row("T001", exact=False, runtime_accepted=True),
            _row("T002", exact=True, runtime_accepted=False),
            _row("T003", exact=False, runtime_accepted=True),
            _row("T004", exact=True, runtime_accepted=False),
        ],
    )
    _write_summary(
        candidate,
        [
            _row("T001", exact=True, runtime_accepted=False),
            _row("T002", exact=False, runtime_accepted=True),
            _row("T003", exact=False, runtime_accepted=True),
            _row("T004", exact=True, runtime_accepted=False),
        ],
    )

    report = build_report(RunSpec("base", (baseline,)), RunSpec("new", (candidate,)))

    assert report["baseline"]["exact_gold"]["accuracy"] == 0.5
    assert report["candidate"]["exact_gold"]["accuracy"] == 0.5
    assert [item["task_id"] for item in report["comparison"]["improved"]] == ["T001"]
    assert [item["task_id"] for item in report["comparison"]["regressed"]] == ["T002"]
    assert [item["task_id"] for item in report["comparison"]["still_wrong"]] == ["T003"]
    assert [item["task_id"] for item in report["comparison"]["still_correct"]] == ["T004"]
    assert "runtime_accept" not in json.dumps(report)


def test_retry_roots_make_latest_task_attempt_final_and_separate_infrastructure(tmp_path: Path) -> None:
    run_root = tmp_path / "candidate"
    retry_one = tmp_path / "candidate_infra_retry_01"
    retry_two = tmp_path / "candidate_infra_retry_02"
    _write_summary(
        run_root,
        [
            _row("T001", exact=None, evaluation_status="unresolved_provider_error"),
            _row("T002", exact=None, evaluation_status="task_wall_timeout"),
            _row("T003", exact=False),
            _row("T004", exact=None, evaluation_status="unresolved_provider_error"),
        ],
    )
    _write_summary(
        retry_one,
        [
            _row("T001", exact=True),
            _row("T002", exact=None, evaluation_status="provider_timeout"),
            _row("T004", exact=None, evaluation_status="unresolved_provider_error"),
        ],
    )
    _write_summary(retry_two, [_row("T002", exact=False)])

    loaded = load_run(RunSpec("candidate", (run_root,), discover_retries=True))

    assert loaded["status_counts"][CORRECT] == 1
    assert loaded["status_counts"][SEMANTIC_WRONG] == 2
    assert loaded["status_counts"][INFRA_PROVIDER] == 1
    assert loaded["status_counts"][INFRA_TIMEOUT] == 0
    assert loaded["retry_adjudication"] == {
        "tasks_retried": 3,
        "infra_recovered": 2,
        "infra_recovered_to_correct": 1,
        "infra_recovered_to_semantic_wrong": 1,
        "infra_unresolved": 1,
    }
    assert loaded["tasks"][("ritbench", "T002")]["status"] == SEMANTIC_WRONG
    assert loaded["tasks"][("ritbench", "T004")]["status"] == INFRA_PROVIDER


def test_cycle_summary_attempts_are_followed_in_retry_order(tmp_path: Path) -> None:
    workdir = tmp_path / "work"
    initial = _write_summary(
        workdir / "runs" / "base",
        [_row("T001", exact=None, evaluation_status="unresolved_provider_error")],
    )
    retry = _write_summary(workdir / "runs" / "base_infra_retry_01", [_row("T001", exact=True)])
    cycle_root = tmp_path / "cycle"
    cycle_root.mkdir()
    cycle_summary = cycle_root / "cycle_summary.json"
    cycle_summary.write_text(
        json.dumps(
            {
                "jobs": [
                    {
                        "name": "rit",
                        "dataset": "ritbench",
                        "workdir": str(workdir),
                        "initial_attempt": {"attempt_index": 0, "summary_path": str(initial)},
                        "infrastructure_retry_runs": [
                            {"attempt_index": 1, "summary_path": str(retry)}
                        ],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    loaded = load_run(RunSpec("cycle", (cycle_root,)))

    task = loaded["tasks"][("ritbench", "T001")]
    assert task["initial_status"] == INFRA_PROVIDER
    assert task["status"] == CORRECT
    assert task["attempt_count"] == 2
    assert loaded["retry_adjudication"]["infra_recovered_to_correct"] == 1


def test_nested_public_runtime_stop_reason_is_infrastructure_not_semantic(tmp_path: Path) -> None:
    root = tmp_path / "run"
    runtime_result = {
        "attempts": [
            {
                "reflection_report": {
                    "failure_families": ["provider_error"],
                    "stop_reasons": ["provider_timeout"],
                }
            }
        ]
    }
    _write_summary(
        root,
        [
            _row(
                "T001",
                exact=None,
                evaluation_status="",
                runtime_result=runtime_result,
            )
        ],
    )

    loaded = load_run(RunSpec("run", (root,)))

    assert loaded["status_counts"][INFRA_TIMEOUT] == 1
    assert loaded["status_counts"][SEMANTIC_WRONG] == 0


def test_generic_report_success_is_not_treated_as_exact_gold(tmp_path: Path) -> None:
    root = tmp_path / "run"
    row = _row("T001", exact=None, evaluation_status="artifact_valid")
    row["scored_task"] = True
    row["benchmark_report"] = {
        "source": "artifact_validator",
        "metric_scope": "workbook can be opened",
        "scored": True,
        "success": True,
    }
    _write_summary(root, [row])

    loaded = load_run(RunSpec("run", (root,)))

    assert loaded["status_counts"]["unscored"] == 1
    assert loaded["exact_gold"]["correct"] == 0


def test_taxonomy_uses_only_public_evidence_and_gold_contributes_counts_only(tmp_path: Path) -> None:
    root = tmp_path / "run"
    public_runtime = {
        "attempts": [
            {
                "semantic_risk_report": {
                    "blocking_issues": [
                        {
                            "code": "join_cardinality_expansion",
                            "message": "Public row-count evidence shows a many-to-many merge.",
                            "expected_values": "pivot SECRET_NESTED_EXPECTED_VALUE",
                        }
                    ]
                }
            }
        ]
    }
    report_extra = {
        "success": False,
        "gold": "SECRET_GOLD_VALUE",
        "evaluator_diff": "pivot formula target range SECRET_EVALUATOR_TEXT",
        "details": {
            "value_mismatch_count": 7,
            "style_mismatch_count": 2,
            "expected_values": ["SECRET_EXPECTED_VALUE"],
        },
    }
    row = _row(
        "T001",
        exact=False,
        task_objective="Combine two public tables.",
        runtime_result=public_runtime,
        report_extra=report_extra,
    )
    row["score_rule"] = "SECRET_SCORE_RULE"
    _write_summary(root, [row])

    loaded = load_run(RunSpec("run", (root,)))
    task = loaded["tasks"][("ritbench", "T001")]
    serialized = json.dumps({key: value for key, value in loaded.items() if key != "tasks"}) + json.dumps(task)

    assert task["failure_taxonomy"] == {
        "families": ["join_key_cardinality"],
        "confidence": "public_diagnostic",
    }
    assert task["gold_difference_counts"] == {
        "details.style_mismatch_count": 2,
        "details.value_mismatch_count": 7,
    }
    assert "pivot_shape" not in loaded["failure_taxonomy"]["counts"]
    assert "SECRET_" not in serialized
    assert "score_rule" not in serialized


def test_manifest_and_cli_write_json_and_markdown(tmp_path: Path, capsys) -> None:
    _write_summary(tmp_path / "baseline", [_row("T001", exact=False)])
    _write_summary(tmp_path / "candidate", [_row("T001", exact=True)])
    manifest = tmp_path / "analysis_manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "baseline": {"label": "old", "sources": ["baseline"]},
                "candidate": {"label": "new", "sources": ["candidate"]},
                "output_dir": "report",
            }
        ),
        encoding="utf-8",
    )

    report, json_path, markdown_path = analyze_manifest(manifest)

    assert report["comparison"]["counts"]["improved"] == 1
    assert report["candidate"]["status_tasks"][CORRECT] == [
        {"dataset": "ritbench", "task_id": "T001"}
    ]
    assert report["candidate"]["task_adjudications"][0]["status"] == CORRECT
    assert json_path.is_file()
    assert markdown_path.is_file()
    assert "Exact-Gold Summary" in markdown_path.read_text(encoding="utf-8")
    assert main(["--manifest", str(manifest)]) == 0
    assert "parallel_cycle_analysis.json" in capsys.readouterr().out


def test_cli_accepts_direct_roots(tmp_path: Path) -> None:
    baseline = tmp_path / "baseline"
    candidate = tmp_path / "candidate"
    output = tmp_path / "output"
    _write_summary(baseline, [_row("T001", exact=True)])
    _write_summary(candidate, [_row("T001", exact=True)])

    assert (
        main(
            [
                "--baseline",
                str(baseline),
                "--candidate",
                str(candidate),
                "--output-dir",
                str(output),
            ]
        )
        == 0
    )
    assert (output / "parallel_cycle_analysis.json").is_file()
    assert (output / "parallel_cycle_analysis.md").is_file()
