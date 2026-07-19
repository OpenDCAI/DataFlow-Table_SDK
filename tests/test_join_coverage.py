from __future__ import annotations

from pathlib import Path

from processing_sdk_cc.internal.runtime.join_coverage import build_public_join_coverage_report, compact_join_coverage_for_prompt


def test_join_coverage_reports_safe_left_preserve_noop(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "input4.csv").write_text("idNum,policePrecinct,lat\n1,10,44.9\n2,11,45.1\n", encoding="utf-8")
    (workspace / "input5.csv").write_text("idNum,policePrecinct,MDC\n1,10,A\n2,11,B\n", encoding="utf-8")

    report = build_public_join_coverage_report(
        task_objective="Merge input4 and input5 through common key columns.",
        script_text="import pandas as pd\npd.read_csv('input4.csv')\npd.read_csv('input5.csv')",
        workspace_dir=workspace,
    )
    compact = compact_join_coverage_for_prompt(report)
    best = compact["required_groups"][0]["pair_evidence"][0]

    assert report["loads_all_required_merge_inputs"] is True
    assert best["best_key_columns"] == ["idNum", "policePrecinct"]
    assert best["left_unmatched_rows"] == 0
    assert best["right_duplicate_key_rows"] == 0
    assert best["safe_left_preserve_noop"] is True


def test_join_coverage_reports_missing_right_keys(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "input4.csv").write_text("idNum,policePrecinct,lat\n1,10,44.9\n2,11,45.1\n", encoding="utf-8")
    (workspace / "input5.csv").write_text("idNum,policePrecinct,MDC\n1,10,A\n", encoding="utf-8")

    report = build_public_join_coverage_report(
        task_objective="Merge input4 and input5 through common key columns.",
        script_text="import pandas as pd\npd.read_csv('input4.csv')\npd.read_csv('input5.csv')",
        workspace_dir=workspace,
    )
    compact = compact_join_coverage_for_prompt(report)
    best = compact["required_groups"][0]["pair_evidence"][0]

    assert best["best_key_columns"] == ["idNum", "policePrecinct"]
    assert best["left_unmatched_rows"] == 1
    assert best["safe_left_preserve_noop"] is False


def test_join_coverage_reports_duplicate_right_keys(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "input4.csv").write_text("idNum,policePrecinct,lat\n1,10,44.9\n2,11,45.1\n", encoding="utf-8")
    (workspace / "input5.csv").write_text("idNum,policePrecinct,MDC\n1,10,A\n1,10,B\n2,11,C\n", encoding="utf-8")

    report = build_public_join_coverage_report(
        task_objective="Merge input4 and input5 through common key columns.",
        script_text="import pandas as pd\npd.read_csv('input4.csv')\npd.read_csv('input5.csv')",
        workspace_dir=workspace,
    )
    compact = compact_join_coverage_for_prompt(report)
    best = compact["required_groups"][0]["pair_evidence"][0]

    assert best["best_key_columns"] == ["idNum", "policePrecinct"]
    assert best["right_duplicate_key_rows"] == 1
    assert best["safe_left_preserve_noop"] is False


def test_join_coverage_marks_required_loaded_inputs(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "input4.csv").write_text("idNum,x\n1,a\n", encoding="utf-8")
    (workspace / "input5.csv").write_text("idNum,y\n1,b\n", encoding="utf-8")

    report = build_public_join_coverage_report(
        task_objective="Merge input4 and input5.",
        script_text="import pandas as pd\npd.read_csv('input4.csv')",
        workspace_dir=workspace,
    )

    assert report["loads_all_required_merge_inputs"] is False
    assert report["groups"][0]["missing_loaded_inputs"] == ["input5.csv"]


def test_join_coverage_treats_basename_mapping_reference_as_loaded(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "input4.csv").write_text("idNum,x\n1,a\n", encoding="utf-8")
    (workspace / "input5.csv").write_text("idNum,y\n1,b\n", encoding="utf-8")

    report = build_public_join_coverage_report(
        task_objective="Merge input4 and input5.",
        script_text=(
            "import pandas as pd\n"
            "files = load_inputs(args.input)\n"
            "inp4 = files['input4.csv']\n"
            "inp5 = files['input5.csv']\n"
        ),
        workspace_dir=workspace,
    )

    assert report["loads_all_required_merge_inputs"] is True
    assert report["groups"][0]["missing_loaded_inputs"] == []
