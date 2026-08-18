from __future__ import annotations

import json
from pathlib import Path

from tableflow_bench.processing.scoring import _manifest_task_uids


def test_manifest_task_uids_scope_sampled_scoring(tmp_path: Path) -> None:
    path = tmp_path / "run_manifest.json"
    path.write_text(
        json.dumps({"task_uids": ["Debugging/01_09", "Template/01_02"]}),
        encoding="utf-8",
    )

    assert _manifest_task_uids(path) == {"Debugging/01_09", "Template/01_02"}


def test_legacy_manifest_falls_back_to_full_scoring(tmp_path: Path) -> None:
    path = tmp_path / "run_manifest.json"
    path.write_text(json.dumps({"task_count": 321}), encoding="utf-8")

    assert _manifest_task_uids(path) is None
