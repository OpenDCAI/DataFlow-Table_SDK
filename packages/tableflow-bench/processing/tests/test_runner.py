from __future__ import annotations

from pathlib import Path

from openpyxl import Workbook

from tableflow_bench.processing.adapters import BackendAdapter
from tableflow_bench.processing.dataset import OfflineOracle, SpreadsheetBenchTask
from tableflow_bench.processing.models import AdapterResult
from tableflow_bench.processing.runner import _run_task_with_retries, read_records


class SequenceAdapter(BackendAdapter):
    name = "test"

    def __init__(self, statuses: list[str]) -> None:
        self.statuses = statuses
        self.calls = 0
        self.model = "test-model"

    def run(self, task, workspace, trace_dir):  # type: ignore[no-untyped-def]
        del task, trace_dir
        status = self.statuses[self.calls]
        self.calls += 1
        if status == "completed":
            workbook = Workbook()
            workbook.save(workspace.output_path)
            return AdapterResult(status="completed", latency_sec=1, output_path=str(workspace.output_path))
        return AdapterResult(
            status=status,
            latency_sec=1,
            error="simulated",
            retryable=status == "infra_failure",
        )


def _task(tmp_path: Path) -> SpreadsheetBenchTask:
    input_path = tmp_path / "input.xlsx"
    gold_path = tmp_path / "gold.xlsx"
    for path in (input_path, gold_path):
        workbook = Workbook()
        workbook.save(path)
    return SpreadsheetBenchTask(
        category="Debugging",
        source_id="case-1",
        instruction="Edit the workbook.",
        input_path=input_path,
        oracle=OfflineOracle(gold_path=gold_path, answer_position="Sheet!A1", criteria=()),
    )


def test_infrastructure_failure_retries_then_keeps_output(tmp_path: Path) -> None:
    adapter = SequenceAdapter(["infra_failure", "completed"])
    records = _run_task_with_retries(
        _task(tmp_path),
        adapter=adapter,
        root=tmp_path / "run",
        model="test-model",
        max_infra_attempts=10,
    )
    assert [record.status for record in records] == ["infra_failure", "completed"]
    assert Path(records[-1].output_path or "").is_file()


def test_agent_failure_is_not_resampled(tmp_path: Path) -> None:
    adapter = SequenceAdapter(["agent_failure", "completed"])
    records = _run_task_with_retries(
        _task(tmp_path),
        adapter=adapter,
        root=tmp_path / "run",
        model="test-model",
        max_infra_attempts=10,
    )
    assert [record.status for record in records] == ["agent_failure"]
    assert adapter.calls == 1


def test_read_records_recovers_interrupted_attempt_journals(tmp_path: Path) -> None:
    adapter = SequenceAdapter(["infra_failure"])
    records = _run_task_with_retries(
        _task(tmp_path),
        adapter=adapter,
        root=tmp_path / "run",
        model="test-model",
        max_infra_attempts=1,
    )
    results_path = tmp_path / "run" / "results.jsonl"

    recovered = read_records(results_path)

    assert len(recovered) == 1
    assert recovered[0]["task_uid"] == records[0].task_uid
    assert recovered[0]["status"] == "infra_failure"
