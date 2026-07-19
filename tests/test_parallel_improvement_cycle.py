from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

import processing_sdk_cc.internal.bench.run_parallel_improvement_cycle as cycle_runner
from processing_sdk_cc.internal.bench.run_parallel_improvement_cycle import (
    build_benchmark_command,
    run_cycle,
    select_scoreable_cohort,
    unresolved_infrastructure_tasks,
    validate_manifest,
)


def _manifest() -> dict:
    return {
        "provider_rpm_limit": 180,
        "jobs": [
            {
                "name": "rit-full",
                "dataset": "ritbench",
                "dataset_root": "data/rit",
                "output_root": "runs/rit",
                "limit": 90,
            }
        ],
    }


def _clean_summary(
    dataset: str,
    tasks: list[str],
    *,
    unresolved: list[str] | None = None,
    offline_success: int | None = None,
) -> dict:
    unresolved = list(unresolved or [])
    scored_tasks = [task for task in tasks if task not in unresolved]
    if offline_success is None:
        offline_success = len(scored_tasks)
    return {
        "dataset": dataset,
        "task_count": len(tasks),
        "generation_mode": "fresh_online",
        "script_replay_enabled": False,
        "script_replay_only": False,
        "public_finalizer_mode": "contract_only",
        "offline_success": offline_success,
        "scored_task_count": len(scored_tasks),
        "unscored_task_count": 0,
        "unresolved_infrastructure_tasks": unresolved,
        "rows": [
            {
                "task_id": task,
                "offline_success": task not in unresolved,
                "scored_task": task not in unresolved,
                "evaluation_status": "scored" if task not in unresolved else "unresolved_provider_error",
            }
            for task in tasks
        ],
    }


def _write_summary(workdir: Path, output_root: str, dataset: str, summary: dict) -> None:
    path = workdir / output_root / dataset / "summary.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(summary), encoding="utf-8")


def _command_value(command: list[str], option: str) -> str:
    return command[command.index(option) + 1]


def _command_tasks(command: list[str]) -> list[str]:
    if "--tasks" not in command:
        return []
    return command[command.index("--tasks") + 1 :]


def _configure_provider_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DF_LAB_API_URL", "http://provider.test:13000")
    monkeypatch.setenv("DF_LAB_API_KEY", "unit-test-secret-that-must-not-be-persisted")


def test_manifest_rejects_aggregate_rpm_above_provider_contract() -> None:
    manifest = _manifest()
    manifest["provider_rpm_limit"] = 201
    with pytest.raises(ValueError, match="between 1 and 200"):
        validate_manifest(manifest)


def test_manifest_rejects_protected_extra_args_and_inline_api_key() -> None:
    manifest = _manifest()
    manifest["jobs"][0]["extra_args"] = ["--provider-rpm-limit=201"]
    with pytest.raises(ValueError, match="protected options"):
        validate_manifest(manifest)

    manifest = _manifest()
    manifest["jobs"][0]["api_key"] = "must-not-be-accepted"
    with pytest.raises(ValueError, match="credentials from the environment"):
        validate_manifest(manifest)

    manifest = _manifest()
    manifest["jobs"][0]["task_retries"] = 1
    with pytest.raises(ValueError, match="task_retries must be 0"):
        validate_manifest(manifest)


def test_command_enforces_clean_general_capability_settings_without_exposing_key(monkeypatch) -> None:
    _configure_provider_environment(monkeypatch)
    job = _manifest()["jobs"][0]
    command = build_benchmark_command(job, provider_rpm_limit=180)

    assert "--fresh-online" in command
    assert command[command.index("--public-finalizer-mode") + 1] == "contract_only"
    assert "--no-node-model-routing" in command
    assert command[command.index("--incremental-provider-retries") + 1] == "9"
    assert command[command.index("--provider-rpm-limit") + 1] == "180"
    assert command[command.index("--task-retries") + 1] == "0"
    assert command[command.index("--limit") + 1] == "90"
    assert "--api-key" not in command
    assert "unit-test-secret-that-must-not-be-persisted" not in command


def test_infrastructure_retry_command_contains_only_unresolved_tasks(monkeypatch) -> None:
    _configure_provider_environment(monkeypatch)
    job = _manifest()["jobs"][0]
    command = build_benchmark_command(
        job,
        provider_rpm_limit=180,
        retry_tasks=["T003", "T009"],
        retry_output_root="runs/retry",
    )

    assert "--limit" not in command
    task_index = command.index("--tasks")
    assert command[task_index + 1 :] == ["T003", "T009"]
    assert command[command.index("--output-root") + 1] == "runs/retry"


def test_only_explicit_infrastructure_tasks_are_selected_for_retry() -> None:
    summary = {
        "unresolved_infrastructure_tasks": ["T009", "T003", "T009"],
        "rows": [
            {"task_id": "T001", "offline_success": False, "evaluation_status": "scored"},
        ],
    }
    assert unresolved_infrastructure_tasks(summary) == ["T003", "T009"]


def test_scoreable_cohort_uses_file_presence_without_exposing_offline_files(tmp_path) -> None:
    root = tmp_path / "finch"
    grounded = root / "T001"
    (grounded / "raw").mkdir(parents=True)
    (grounded / "raw" / "input.xlsx").write_bytes(b"public")
    (grounded / "gt.xlsx").write_bytes(b"offline")
    no_gold = root / "T002"
    (no_gold / "raw").mkdir(parents=True)
    (no_gold / "raw" / "input.xlsx").write_bytes(b"public")
    no_input = root / "T003"
    no_input.mkdir(parents=True)
    (no_input / "gt.xlsx").write_bytes(b"offline")
    job = {
        "dataset_root": str(root),
        "cohort": {"require_raw_inputs": True, "require_offline_files": ["gt.xlsx"]},
    }

    selected = select_scoreable_cohort(job, workdir=tmp_path)

    assert selected == ["T001"]


def test_clean_semantic_failure_is_resumed_and_never_retried(tmp_path, monkeypatch) -> None:
    _configure_provider_environment(monkeypatch)
    manifest = {
        "cycle_root": str(tmp_path / "cycle"),
        "provider_rpm_limit": 180,
        "max_infrastructure_retries": 3,
        "jobs": [
            {
                "name": "semantic-only",
                "dataset": "ritbench",
                "dataset_root": "data/rit",
                "output_root": "runs/semantic",
                "workdir": str(tmp_path),
                "tasks": ["T001", "T002"],
            }
        ],
    }
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    _write_summary(
        tmp_path,
        "runs/semantic",
        "ritbench",
        _clean_summary("ritbench", ["T001", "T002"], offline_success=1),
    )

    def fail_if_called(*args, **kwargs):
        raise AssertionError("a clean semantic failure must not invoke the provider")

    monkeypatch.setattr(cycle_runner.subprocess, "run", fail_if_called)
    result = run_cycle(manifest_path)

    job = result["jobs"][0]
    assert result["status"] == "completed"
    assert job["initial_summary_resumed"] is True
    assert job["semantic_failure_count"] == 1
    assert job["infrastructure_retries_used"] == 0
    assert job["provider_invocation_count"] == 0


def test_retry_rounds_are_fair_and_retry_only_infrastructure_tasks(tmp_path, monkeypatch) -> None:
    _configure_provider_environment(monkeypatch)
    manifest = {
        "cycle_root": str(tmp_path / "cycle"),
        "provider_rpm_limit": 180,
        "max_infrastructure_retries": 2,
        "jobs": [
            {
                "name": "job-a",
                "dataset": "ritbench",
                "dataset_root": "data/a",
                "output_root": "runs/a",
                "workdir": str(tmp_path),
                "tasks": ["A_INFRA", "A_SEMANTIC"],
                "max_workers": 20,
            },
            {
                "name": "job-b",
                "dataset": "spreadsheetbench",
                "dataset_root": "data/b",
                "output_root": "runs/b",
                "workdir": str(tmp_path),
                "tasks": ["B_INFRA"],
                "max_workers": 30,
            },
        ],
    }
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    calls: list[tuple[str, list[str], str]] = []

    def fake_run(command, *, cwd, check):
        output_root = _command_value(command, "--output-root")
        dataset = _command_value(command, "--dataset")
        tasks = _command_tasks(command)
        calls.append((output_root, tasks, dataset))
        if output_root == "runs/a":
            summary = _clean_summary(dataset, tasks, unresolved=["A_INFRA"], offline_success=0)
        elif output_root == "runs/b":
            summary = _clean_summary(dataset, tasks, unresolved=["B_INFRA"], offline_success=0)
        elif output_root == "runs/a_infra_retry_01":
            summary = _clean_summary(dataset, tasks, unresolved=["A_INFRA"], offline_success=0)
        else:
            summary = _clean_summary(dataset, tasks)
        _write_summary(Path(cwd), output_root, dataset, summary)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(cycle_runner.subprocess, "run", fake_run)
    result = run_cycle(manifest_path)

    assert [item[0] for item in calls] == [
        "runs/a",
        "runs/b",
        "runs/a_infra_retry_01",
        "runs/b_infra_retry_01",
        "runs/a_infra_retry_02",
    ]
    assert calls[2][1] == ["A_INFRA"]
    assert calls[3][1] == ["B_INFRA"]
    assert calls[4][1] == ["A_INFRA"]
    assert all("A_SEMANTIC" not in tasks for _, tasks, _ in calls[2:])
    assert result["status"] == "completed"
    assert result["provider_invocation_count"] == 5
    assert result["jobs"][0]["semantic_failure_count"] == 1


def test_resume_skips_clean_initial_and_retry_summaries_then_continues(tmp_path, monkeypatch) -> None:
    _configure_provider_environment(monkeypatch)
    cycle_root = tmp_path / "cycle"
    manifest = {
        "cycle_root": str(cycle_root),
        "provider_rpm_limit": 180,
        "max_infrastructure_retries": 3,
        "jobs": [
            {
                "name": "resumable",
                "dataset": "ritbench",
                "dataset_root": "data/rit",
                "output_root": "runs/resume",
                "workdir": str(tmp_path),
                "tasks": ["T001"],
            }
        ],
    }
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    _write_summary(
        tmp_path,
        "runs/resume",
        "ritbench",
        _clean_summary("ritbench", ["T001"], unresolved=["T001"], offline_success=0),
    )
    _write_summary(
        tmp_path,
        "runs/resume_infra_retry_01",
        "ritbench",
        _clean_summary("ritbench", ["T001"], unresolved=["T001"], offline_success=0),
    )
    calls: list[str] = []

    def fake_run(command, *, cwd, check):
        output_root = _command_value(command, "--output-root")
        calls.append(output_root)
        _write_summary(
            Path(cwd),
            output_root,
            "ritbench",
            _clean_summary("ritbench", _command_tasks(command)),
        )
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(cycle_runner.subprocess, "run", fake_run)
    result = run_cycle(manifest_path)

    job = result["jobs"][0]
    assert calls == ["runs/resume_infra_retry_02"]
    assert job["status"] == "completed"
    assert job["resumed_attempt_count"] == 2
    assert job["provider_invocation_count"] == 1
    assert [attempt["status"] for attempt in job["infrastructure_retry_runs"]] == [
        "skipped_existing_clean_summary",
        "completed",
    ]
    assert (cycle_root / "cycle_summary.json").is_file()
    assert (cycle_root / "cycle_state.jsonl").is_file()
    assert (cycle_root / "cycle_state.json").is_file()
    persisted_text = "\n".join(
        path.read_text(encoding="utf-8")
        for path in cycle_root.rglob("*")
        if path.is_file()
    )
    assert "unit-test-secret-that-must-not-be-persisted" not in persisted_text


def test_interruption_is_logged_and_next_run_can_recover(tmp_path, monkeypatch) -> None:
    _configure_provider_environment(monkeypatch)
    cycle_root = tmp_path / "cycle"
    manifest = {
        "cycle_root": str(cycle_root),
        "jobs": [
            {
                "name": "interruptible",
                "dataset": "ritbench",
                "dataset_root": "data/rit",
                "output_root": "runs/interrupted",
                "workdir": str(tmp_path),
                "tasks": ["T001"],
            }
        ],
    }
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    def interrupt(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(cycle_runner.subprocess, "run", interrupt)
    with pytest.raises(KeyboardInterrupt):
        run_cycle(manifest_path)

    cycle_state = json.loads((cycle_root / "cycle_state.json").read_text(encoding="utf-8"))
    events = [json.loads(line) for line in (cycle_root / "cycle_state.jsonl").read_text(encoding="utf-8").splitlines()]
    job_state_path = next((cycle_root / "jobs").rglob("state.json"))
    job_state = json.loads(job_state_path.read_text(encoding="utf-8"))
    assert cycle_state["status"] == "interrupted"
    assert job_state["status"] == "interrupted"
    assert any(event["event"] == "attempt_interrupted" for event in events)
    assert any(event["event"] == "cycle_interrupted" for event in events)

    resumed_calls: list[str] = []

    def finish_after_resume(command, *, cwd, check):
        output_root = _command_value(command, "--output-root")
        resumed_calls.append(output_root)
        _write_summary(
            Path(cwd),
            output_root,
            "ritbench",
            _clean_summary("ritbench", _command_tasks(command)),
        )
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(cycle_runner.subprocess, "run", finish_after_resume)
    result = run_cycle(manifest_path)

    assert resumed_calls == ["runs/interrupted"]
    assert result["status"] == "completed"
    assert result["jobs"][0]["status"] == "completed"
