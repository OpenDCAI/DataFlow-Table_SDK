from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tableflow_bench.processing.scoring import _refresh_with_interactive_task


def test_1312_fallback_replaces_only_the_derived_copy(tmp_path: Path):
    derived = tmp_path / "derived.xlsx"
    derived.write_bytes(b"before")
    executable = Path(r"C:\Program Files\Microsoft Office\root\Office16\EXCEL.EXE")

    def fake_run(command, **kwargs):
        destination = Path(command[command.index("-DestinationWorkbook") + 1])
        destination.write_bytes(b"refreshed")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    with patch(
        "tableflow_bench.processing.scoring.subprocess.run",
        side_effect=fake_run,
    ) as run:
        result = _refresh_with_interactive_task(
            derived,
            executable=executable,
            timeout_sec=60,
        )

    assert result is not None
    assert result["ok"] is True
    assert result["startup_method"] == "interactive_scheduled_task"
    assert derived.read_bytes() == b"refreshed"
    run.assert_called_once()

