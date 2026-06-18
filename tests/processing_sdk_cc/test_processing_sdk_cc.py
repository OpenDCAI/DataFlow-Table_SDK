from __future__ import annotations

import json
from pathlib import Path

from processing_sdk_cc.adapters import describe_runtime_components
from processing_sdk_cc.bench.run_bench import load_manifest_tasks, redacted_config, resolve_tasks
from processing_sdk_cc.bench.summarize_results import summarize_records
from processing_sdk_cc.config import ProcessingSDKCCConfig
from processing_sdk_cc.entry import ProcessingSDKEntry


class Args:
    dataset = "ritbench"
    tasks = None
    task_range = None
    manifest = None


def test_config_for_dataset_uses_presets() -> None:
    cfg = ProcessingSDKCCConfig.for_dataset("spreadsheetbench", model="claude-sonnet-4-6-thinking")

    assert cfg.input_path.endswith("SpreadsheetBench_verified_400_public")
    assert cfg.output_prefix == "sdk_cc_spreadsheet"
    assert cfg.excel_recalc is True
    assert cfg.model == "claude-sonnet-4-6-thinking"


def test_entry_builds_sdk_processing_cli_command() -> None:
    cfg = ProcessingSDKCCConfig.for_dataset("ritbench", model="claude-sonnet-4-6-thinking", dry_run=True)
    entry = ProcessingSDKEntry(cfg)

    command = entry.build_cli_command("T001")

    assert "--execution-strategy" in command
    assert "sdk_processing" in command
    assert "--tasks" in command
    assert "T001" in command
    assert "--input-path" in command
    assert cfg.input_path in command


def test_entry_dry_run_does_not_call_model() -> None:
    cfg = ProcessingSDKCCConfig.for_dataset("ritbench", model="claude-sonnet-4-6-thinking", dry_run=True)

    result = ProcessingSDKEntry(cfg).run_task("T001")

    assert result.status == "dry_run"
    assert result.dry_run is True
    assert result.command


def test_runtime_component_description_lists_subagents() -> None:
    components = describe_runtime_components()

    assert components["entrypoint"].endswith("sdk_processing")
    assert "csv_rule_binder" in components["subagents"]
    assert "workbook_editor" in components["subagents"]


def test_manifest_loader_accepts_records_and_task_ids(tmp_path: Path) -> None:
    manifest = tmp_path / "tasks.json"
    manifest.write_text(
        json.dumps({"records": [{"task_id": "T001"}, {"task_id": "T002"}]}),
        encoding="utf-8",
    )

    assert load_manifest_tasks(manifest) == ["T001", "T002"]

    manifest.write_text(json.dumps({"task_ids": ["T003"]}), encoding="utf-8")
    assert load_manifest_tasks(manifest) == ["T003"]


def test_resolve_tasks_deduplicates_range_and_explicit() -> None:
    args = Args()
    args.tasks = ["T001", "T002"]
    args.task_range = [1, 3]

    assert resolve_tasks(args) == ["T001", "T002", "T003"]


def test_redacted_config_hides_api_key() -> None:
    cfg = ProcessingSDKCCConfig.for_dataset("ritbench", api_key="secret")

    assert redacted_config(cfg)["api_key"] == "<redacted>"


def test_summarize_records_counts_cost_and_cache() -> None:
    summary = summarize_records(
        [
            {
                "status": "completed",
                "success": True,
                "elapsed_sec": 2,
                "usage": {
                    "total_cost_usd": 1.5,
                    "usage": {
                        "input_tokens": 100,
                        "cache_read_input_tokens": 80,
                        "output_tokens": 20,
                    },
                },
            },
            {"status": "completed", "success": False, "elapsed_sec": 4, "usage": {}},
        ]
    )

    assert summary["completed_count"] == 2
    assert summary["success_count"] == 1
    assert summary["accuracy"] == 0.5
    assert summary["cache_hit_rate"] == 0.8
