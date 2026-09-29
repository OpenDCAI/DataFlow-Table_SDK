from __future__ import annotations

import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from openpyxl import Workbook
import yaml

from tableflow_bench.processing.contracts import (
    AdapterOutcome,
    BenchmarkCase,
    OracleSpec,
)
from tableflow_bench.processing.runner import (
    _failure_diagnostics,
    read_records,
    run_backend,
)


def workbook(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    book = Workbook()
    book.save(path)


def case(root: Path) -> BenchmarkCase:
    category_root = root / "data" / "Template"
    input_path = category_root / "input.xlsx"
    gold_path = category_root / "gold.xlsx"
    workbook(input_path)
    workbook(gold_path)
    config_root = root / "SWE-agent" / "config"
    config_root.mkdir(parents=True)
    (config_root / "spreadsheet.yaml").write_text(
        yaml.safe_dump(
            {
                "agent": {
                    "templates": {
                        "instance_template": (
                            "{{instruction}} {{spreadsheet_path}} {{output_path}}"
                        )
                    },
                    "model": {"per_instance_call_limit": 50},
                }
            }
        ),
        encoding="utf-8",
    )
    tool_root = root / "SWE-agent" / "tools"
    view_xlsx = tool_root / "view_xlsx" / "bin" / "view_xlsx"
    submit = tool_root / "submit" / "bin" / "submit"
    view_xlsx.parent.mkdir(parents=True)
    submit.parent.mkdir(parents=True)
    view_xlsx.write_text("print('view')\n", encoding="utf-8")
    submit.write_text('echo "<<SWE_AGENT_SUBMISSION>>"\n', encoding="utf-8")
    return BenchmarkCase(
        category="Template",
        source_id="06_05",
        instruction="Complete the model.",
        input_path=input_path,
        category_root=category_root,
        oracle=OracleSpec(gold_path, "Sheet!A1", ()),
    )


class SequenceAdapter:
    name = "fake"

    def __init__(self, outcomes: list[str]) -> None:
        self.outcomes = outcomes
        self.calls = 0
        self.prompts: list[str | None] = []

    def run(self, request):  # type: ignore[no-untyped-def]
        self.prompts.append(request.prompt)
        status = self.outcomes[self.calls]
        self.calls += 1
        if status == "completed":
            workbook(request.workspace.output_path)
            return AdapterOutcome(
                status="completed",
                duration_sec=1,
                output_path=str(request.workspace.output_path),
            )
        return AdapterOutcome(
            status="infra_failure",
            duration_sec=1,
            retryable=True,
            error="503 service unavailable",
        )


class ProviderFailureAdapter:
    name = "fake"

    def __init__(self, recover: bool = False) -> None:
        self.recover = recover
        self.calls = 0

    def run(self, request):  # type: ignore[no-untyped-def]
        self.calls += 1
        if self.recover:
            workbook(request.workspace.output_path)
            return AdapterOutcome(
                status="completed",
                duration_sec=1,
                output_path=str(request.workspace.output_path),
            )
        return AdapterOutcome(
            status="infra_failure",
            duration_sec=1,
            retryable=True,
            error="Provider halted: quota_exhausted",
        )


class RunnerTests(unittest.TestCase):
    def test_failure_diagnostics_preserve_capability_signals(self) -> None:
        locked = _failure_diagnostics(
            AdapterOutcome(
                status="agent_failure",
                duration_sec=1,
                error="PermissionError: [WinError 32] file is in use",
            )
        )
        self.assertEqual(locked["kind"], "workspace_file_lock")
        self.assertTrue(locked["capability_analysis_candidate"])
        self.assertEqual(
            locked["paper_failure_category_if_unsuccessful"],
            "Format/Output Error",
        )
        self.assertEqual(locked["paper_scoring_disposition"], "score_zero")

        turn_limit = _failure_diagnostics(
            AdapterOutcome(
                status="agent_failure",
                duration_sec=1,
                error="SpreadsheetBench 2 model call limit reached (50)",
                metadata={"model_call_limit_reached": True},
            )
        )
        self.assertEqual(
            turn_limit["paper_failure_category_if_unsuccessful"],
            "Turn Limit Exceeded",
        )
        self.assertTrue(turn_limit["capability_analysis_candidate"])

    def test_retry_resume_and_opaque_runtime_path(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            selected = case(root / "dataset")
            adapter = SequenceAdapter(["infra_failure", "completed"])
            run_root = root / "runs" / "smoke"
            with patch(
                "tableflow_bench.processing.runner.make_adapter",
                return_value=adapter,
            ):
                summary = run_backend(
                    [selected],
                    backend="our",
                    model="claude-sonnet-5",
                    base_url="https://gateway.example",
                    api_key="secret",
                    run_root=run_root,
                    max_infra_attempts=3,
                )
            self.assertEqual(summary["status_counts"], {"completed": 1})
            self.assertEqual(adapter.calls, 2)
            self.assertEqual(adapter.prompts, [None, None])
            records = read_records(run_root / "our" / "records.jsonl")
            self.assertEqual([row["status"] for row in records], ["infra_failure", "completed"])
            work_dirs = [path.name for path in (run_root / "our" / "work").iterdir()]
            self.assertEqual(work_dirs, [selected.opaque_id])
            self.assertNotIn(selected.source_id, work_dirs[0])
            manifest = json.loads(
                (run_root / "our" / "manifest.json").read_text(encoding="utf-8")
            )
            self.assertEqual(manifest["model"], "claude-sonnet-5")
            self.assertEqual(manifest["model_call_limit"], 50)
            self.assertEqual(manifest["prompt_transport"], "utf-8-lf")
            self.assertEqual(
                manifest["backend_input_contract"],
                "public_dataset_instruction_only",
            )
            self.assertFalse(manifest["oracle_files_staged"])
            self.assertEqual(
                records[-1]["metadata"]["prompt_transport"],
                "utf-8-lf",
            )

            never_called = SequenceAdapter(["completed"])
            with patch(
                "tableflow_bench.processing.runner.make_adapter",
                return_value=never_called,
            ):
                run_backend(
                    [selected],
                    backend="our",
                    model="claude-sonnet-5",
                    base_url="https://gateway.example",
                    api_key="secret",
                    run_root=run_root,
                    max_infra_attempts=3,
                )
            self.assertEqual(never_called.calls, 0)

    def test_resume_rejects_changed_model(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            selected = case(root / "dataset")
            adapter = SequenceAdapter(["completed"])
            run_root = root / "runs" / "smoke"
            with patch(
                "tableflow_bench.processing.runner.make_adapter",
                return_value=adapter,
            ):
                run_backend(
                    [selected],
                    backend="our",
                    model="claude-sonnet-5",
                    base_url="https://gateway.example",
                    api_key="secret",
                    run_root=run_root,
                )
                with self.assertRaisesRegex(ValueError, "model"):
                    run_backend(
                        [selected],
                        backend="our",
                        model="different-model",
                        base_url="https://gateway.example",
                        api_key="secret",
                        run_root=run_root,
                    )

                with self.assertRaisesRegex(ValueError, "adapter_contract"):
                    run_backend(
                        [selected],
                        backend="our",
                        model="claude-sonnet-5",
                        base_url="https://gateway.example",
                        api_key="secret",
                        run_root=run_root,
                        adapter_contract={"provider_protocol": "anthropic-messages"},
                    )

    def test_provider_failure_halts_and_same_command_resumes(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            selected = case(root / "dataset")
            run_root = root / "runs" / "provider-resume"
            with patch(
                "tableflow_bench.processing.runner.make_adapter",
                return_value=ProviderFailureAdapter(),
            ):
                with self.assertRaisesRegex(RuntimeError, "quota_exhausted"):
                    run_backend(
                        [selected],
                        backend="our",
                        model="claude-sonnet-5",
                        base_url="https://gateway.example",
                        api_key="secret",
                        run_root=run_root,
                        max_infra_attempts=3,
                    )
            records = read_records(run_root / "our" / "records.jsonl")
            self.assertEqual(len(records), 1)
            self.assertEqual(records[0]["attempt"], 1)
            self.assertEqual(
                records[0]["metadata"]["failure_diagnostics"]["kind"],
                "provider_failure",
            )
            self.assertFalse(
                records[0]["metadata"]["failure_diagnostics"][
                    "capability_analysis_candidate"
                ]
            )
            self.assertTrue((run_root / "our" / "provider_halt.json").is_file())

            with patch(
                "tableflow_bench.processing.runner.make_adapter",
                return_value=ProviderFailureAdapter(recover=True),
            ):
                summary = run_backend(
                    [selected],
                    backend="our",
                    model="claude-sonnet-5",
                    base_url="https://gateway.example",
                    api_key="secret",
                    run_root=run_root,
                    max_infra_attempts=3,
                )
            self.assertEqual(summary["status_counts"], {"completed": 1})
            records = read_records(run_root / "our" / "records.jsonl")
            self.assertEqual([row["attempt"] for row in records], [1, 2])
            self.assertFalse((run_root / "our" / "provider_halt.json").exists())

    def test_single_worker_provider_halt_never_starts_the_next_task(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            first = case(root / "dataset")
            second = replace(first, source_id="06_06")
            adapter = ProviderFailureAdapter()
            run_root = root / "runs" / "strict-halt"
            with patch(
                "tableflow_bench.processing.runner.make_adapter",
                return_value=adapter,
            ):
                with self.assertRaisesRegex(RuntimeError, "quota_exhausted"):
                    run_backend(
                        [first, second],
                        backend="our",
                        model="claude-sonnet-5",
                        base_url="https://gateway.example",
                        api_key="secret",
                        run_root=run_root,
                        workers=1,
                    )
            self.assertEqual(adapter.calls, 1)
            records = read_records(run_root / "our" / "records.jsonl")
            self.assertEqual([row["task_uid"] for row in records], [first.uid])

    def test_resume_never_overwrites_an_unrecorded_paid_attempt(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            selected = case(root / "dataset")
            run_root = root / "runs" / "orphaned-attempt"
            first_adapter = SequenceAdapter(["completed"])
            with patch(
                "tableflow_bench.processing.runner.make_adapter",
                return_value=first_adapter,
            ):
                run_backend(
                    [selected],
                    backend="our",
                    model="claude-sonnet-5",
                    base_url="https://gateway.example",
                    api_key="secret",
                    run_root=run_root,
                )

            attempt_root = (
                run_root
                / "our"
                / "work"
                / selected.opaque_id
                / "attempt_01"
            )
            sentinel = attempt_root / "logs" / "paid-provider-response.json"
            sentinel.parent.mkdir(parents=True, exist_ok=True)
            sentinel.write_text("paid", encoding="utf-8")
            (attempt_root / "record.json").unlink()
            (run_root / "our" / "records.jsonl").unlink()

            second_adapter = SequenceAdapter(["completed"])
            with patch(
                "tableflow_bench.processing.runner.make_adapter",
                return_value=second_adapter,
            ):
                with self.assertRaisesRegex(RuntimeError, "unrecorded benchmark attempt"):
                    run_backend(
                        [selected],
                        backend="our",
                        model="claude-sonnet-5",
                        base_url="https://gateway.example",
                        api_key="secret",
                        run_root=run_root,
                    )
            self.assertEqual(second_adapter.calls, 0)
            self.assertEqual(sentinel.read_text(encoding="utf-8"), "paid")

if __name__ == "__main__":
    unittest.main()
