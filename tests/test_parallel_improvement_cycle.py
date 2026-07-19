from __future__ import annotations

import pytest

from processing_sdk_cc.internal.bench.run_parallel_improvement_cycle import (
    build_benchmark_command,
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


def test_manifest_rejects_aggregate_rpm_above_provider_contract() -> None:
    manifest = _manifest()
    manifest["provider_rpm_limit"] = 201
    with pytest.raises(ValueError, match="between 1 and 200"):
        validate_manifest(manifest)


def test_command_enforces_clean_general_capability_settings(monkeypatch) -> None:
    monkeypatch.setenv("DF_LAB_API_URL", "http://provider.test:13000")
    monkeypatch.setenv("DF_LAB_API_KEY", "secret")
    job = _manifest()["jobs"][0]
    command = build_benchmark_command(job, provider_rpm_limit=180)

    assert "--fresh-online" in command
    assert command[command.index("--public-finalizer-mode") + 1] == "contract_only"
    assert "--no-node-model-routing" in command
    assert command[command.index("--incremental-provider-retries") + 1] == "9"
    assert command[command.index("--provider-rpm-limit") + 1] == "180"
    assert command[command.index("--task-retries") + 1] == "0"
    assert command[command.index("--limit") + 1] == "90"


def test_infrastructure_retry_command_contains_only_unresolved_tasks(monkeypatch) -> None:
    monkeypatch.setenv("DF_LAB_API_URL", "http://provider.test:13000")
    monkeypatch.setenv("DF_LAB_API_KEY", "secret")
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
