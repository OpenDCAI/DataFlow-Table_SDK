from __future__ import annotations

from processing_sdk_cc.internal.runtime.experience_replay import (
    DEFAULT_INITIAL_LESSON_MATCHES,
    DEFAULT_INITIAL_SKILL_MATCHES,
    DEFAULT_REPLAY_CHECKLIST_BUDGET,
    DEFAULT_REPLAY_LESSON_BUDGET,
    DEFAULT_REPLAY_REPAIR_BIAS_BUDGET,
    MEMORY_PROFILE_DEFAULTS,
    build_experience_replay,
    experience_replay_manifest,
)
from processing_sdk_cc.internal.runtime.memory_snapshot import build_memory_snapshot


def test_experience_replay_manifest_versions_legacy_compact_rules() -> None:
    manifest = experience_replay_manifest()
    group_ids = {item["id"] for item in manifest["legacy_compact_replay_groups"]}

    assert manifest["schema_version"] == "dataflow.sdk_experience_replay_manifest.v1"
    assert manifest["manifest_sha256"]
    assert manifest["legacy_compact_replay_group_count"] >= 10
    assert "csv_multirule_lessons" in group_ids
    assert "spreadsheet_lessons" in group_ids
    assert "single_table_lessons" in group_ids
    assert all(not group_id.startswith("rit_") for group_id in group_ids)
    assert all(item["source_sha256"] and item["source_line_count"] > 0 for item in manifest["legacy_compact_replay_groups"])


def test_experience_replay_manifest_records_budget_defaults() -> None:
    manifest = experience_replay_manifest()

    assert manifest["budget_defaults"] == {
        "initial_skill_match_budget": DEFAULT_INITIAL_SKILL_MATCHES,
        "initial_lesson_match_budget": DEFAULT_INITIAL_LESSON_MATCHES,
        "lesson_budget": DEFAULT_REPLAY_LESSON_BUDGET,
        "checklist_budget": DEFAULT_REPLAY_CHECKLIST_BUDGET,
        "repair_bias_budget": DEFAULT_REPLAY_REPAIR_BIAS_BUDGET,
    }
    assert manifest["memory_profile_defaults"] == MEMORY_PROFILE_DEFAULTS
    assert "DF_PROCESSING_SDK_MEMORY_PROFILE" in manifest["tracked_env_vars"]
    assert "DF_PROCESSING_SDK_REPLAY_LESSON_BUDGET" in manifest["tracked_env_vars"]


def test_experience_replay_memory_profile_compacts_prompt_budget(monkeypatch) -> None:
    monkeypatch.setenv("DF_PROCESSING_SDK_MEMORY_PROFILE", "tiny")

    replay = build_experience_replay(
        task_objective="Open workbook, update formula cells in target range, preserve style, and save.",
        workspace_manifest=[{"local_name": "input.xlsx"}],
        workbook_task_contract={"target_ranges": ["Sheet1!A1:B5"]},
        data_profiling={"workbook": {"sheets": ["Sheet1"]}},
    )

    compaction = replay["replay_compaction"]
    assert compaction["memory_profile"] == "tiny"
    assert compaction["lesson_budget"] == MEMORY_PROFILE_DEFAULTS["tiny"]["lesson_budget"]
    assert compaction["checklist_budget"] == MEMORY_PROFILE_DEFAULTS["tiny"]["checklist_budget"]
    assert compaction["repair_bias_budget"] == MEMORY_PROFILE_DEFAULTS["tiny"]["repair_bias_budget"]
    assert compaction["emitted_lesson_count"] <= MEMORY_PROFILE_DEFAULTS["tiny"]["lesson_budget"]


def test_experience_replay_memory_profile_explicit_budget_override_wins(monkeypatch) -> None:
    monkeypatch.setenv("DF_PROCESSING_SDK_MEMORY_PROFILE", "tiny")
    monkeypatch.setenv("DF_PROCESSING_SDK_REPLAY_LESSON_BUDGET", "5")

    replay = build_experience_replay(
        task_objective="Sort rows by score descending and round the output values.",
        workspace_manifest=[{"local_name": "input.csv"}],
        workbook_task_contract={},
        data_profiling={"input": {"columns": ["score"]}},
    )

    assert replay["replay_compaction"]["memory_profile"] == "tiny"
    assert replay["replay_compaction"]["lesson_budget"] == 5


def test_experience_replay_disable_flag_emits_zero_prompt_memory(monkeypatch) -> None:
    monkeypatch.setenv("DF_PROCESSING_SDK_DISABLE_EXPERIENCE_REPLAY", "1")

    replay = build_experience_replay(
        task_objective="Merge two CSV files by normalized key, aggregate totals, sort descending, and write gt.csv.",
        workspace_manifest=[{"local_name": "left.csv"}, {"local_name": "right.csv"}],
        workbook_task_contract={},
        data_profiling={"left.csv": {"columns": ["id", "value"]}, "right.csv": {"columns": ["id", "label"]}},
    )

    compaction = replay["replay_compaction"]
    assert compaction["memory_profile"] == "off"
    assert compaction["emitted_total_chars"] == 0
    assert compaction["emitted_lesson_count"] == 0
    assert replay["lessons"] == []
    assert replay["preflight_checklist"] == []
    assert replay["repair_bias"] == []
    assert replay["sdk_control_plan"]["required_subagents"] == []
    assert replay["skill_context"]["selected_skills"] == []
    assert replay["lesson_bank_context"]["selected_lessons"] == []
    assert replay["legacy_compact_replay_attribution"]["selected_group_ids"] == []


def test_memory_snapshot_hashes_experience_replay_manifest() -> None:
    snapshot = build_memory_snapshot()

    assert "experience_replay" in snapshot["component_hashes"]
    assert snapshot["counts"]["experience_replay_groups"] >= 10


def test_memory_snapshot_tracks_experience_replay_disable_flag(monkeypatch) -> None:
    monkeypatch.setenv("DF_PROCESSING_SDK_DISABLE_EXPERIENCE_REPLAY", "1")
    monkeypatch.setenv("DF_PROCESSING_SDK_MEMORY_PROFILE", "ultra_compact")
    monkeypatch.setenv("DF_PROCESSING_SDK_SHORT_CONTEXT", "1")
    monkeypatch.setenv("DF_PROCESSING_SDK_ULTRA_COMPACT_PROMPT", "1")

    snapshot = build_memory_snapshot()

    assert snapshot["tracked_env"]["DF_PROCESSING_SDK_DISABLE_EXPERIENCE_REPLAY"] == "1"
    assert snapshot["tracked_env"]["DF_PROCESSING_SDK_MEMORY_PROFILE"] == "ultra_compact"
    assert snapshot["tracked_env"]["DF_PROCESSING_SDK_SHORT_CONTEXT"] == "1"
    assert snapshot["tracked_env"]["DF_PROCESSING_SDK_ULTRA_COMPACT_PROMPT"] == "1"


def test_experience_replay_attribution_tracks_selected_family_groups() -> None:
    workbook = build_experience_replay(
        task_objective="Open workbook, update formula cells in target range, preserve style, and save.",
        workspace_manifest=[{"local_name": "input.xlsx"}],
        workbook_task_contract={"target_ranges": ["Sheet1!A1:B5"]},
        data_profiling={"workbook": {"sheets": ["Sheet1"]}},
    )
    single_table = build_experience_replay(
        task_objective="Sort rows by score descending and round the output values.",
        workspace_manifest=[{"local_name": "input.csv"}],
        workbook_task_contract={},
        data_profiling={"input": {"columns": ["score"]}},
    )

    workbook_groups = workbook["legacy_compact_replay_attribution"]["selected_group_ids"]
    single_groups = single_table["legacy_compact_replay_attribution"]["selected_group_ids"]
    assert "spreadsheet_lessons" in workbook_groups
    assert "spreadsheet_checklist" in workbook_groups
    assert "single_table_lessons" in single_groups
    assert "single_table_checklist" in single_groups
    assert all(not item.startswith("rit_") for item in workbook_groups + single_groups)


def test_explicit_csv_manifest_overrides_formula_word_workbook_heuristic() -> None:
    replay = build_experience_replay(
        task_objective=(
            "Rule 1: Apply z-score standardization using formula (x-mean)/std. "
            "Rule 2: Join input1 and input2, then output gt.csv."
        ),
        workspace_manifest=[{"local_name": "input1.csv"}, {"local_name": "input2.csv"}],
        workbook_task_contract={},
        data_profiling={"inputs": [{"path": "input1.csv", "columns": ["value"]}]},
    )

    assert replay["family"] == "csv_multirule"
    assert "spreadsheet_lessons" not in replay["legacy_compact_replay_attribution"]["selected_group_ids"]
