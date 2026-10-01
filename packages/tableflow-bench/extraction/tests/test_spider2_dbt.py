"""Offline safeguards for Spider 2.0 DBT preparation."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import requests
import duckdb

from tableflow_bench.extraction.spider2_dbt.models import Spider2DbtTask
from tableflow_bench.extraction.spider2_dbt.preflight import load_tasks, run_preflight
from tableflow_bench.extraction.spider2_dbt.resources import materialize_public_workspace
from tableflow_bench.extraction.spider2_dbt.runner import (
    DbtRunRecord,
    HeadlessDbtGenerator,
    OurDbtGenerator,
    _cli_reported_provider_fault,
    _is_infrastructure_failure,
    run_tasks,
    write_submission_metadata,
)
from tableflow_bench.extraction.bird_interact.step_budget import (
    StepBudgetRegistry,
    apply_final_phase_guidance,
)
from tableflow_bench.extraction.bird_interact.usage_ledger import append_usage_event


class Spider2DbtPreparationTests(unittest.TestCase):
    def _make_root(self, directory: str) -> Path:
        root = Path(directory) / "spider2-dbt"
        project = root / "examples" / "demo001"
        project.mkdir(parents=True)
        (root / "examples" / "spider2-dbt.jsonl").write_text(
            json.dumps({"instance_id": "demo001", "instruction": "Build the model.", "type": "DBT"}) + "\n",
            encoding="utf-8",
        )
        (project / "dbt_project.yml").write_text("name: demo\nprofile: demo\n", encoding="utf-8")
        (project / "profiles.yml").write_text("demo: {}\n", encoding="utf-8")
        (project / "demo.duckdb").write_bytes(b"DuckDB")
        (root / "evaluation_suite" / "gold").mkdir(parents=True)
        (root / "evaluation_suite" / "evaluate.py").write_text("# scorer\n", encoding="utf-8")
        (root / "evaluation_suite" / "gold" / "spider2_eval.jsonl").write_text("{}\n", encoding="utf-8")
        return root

    def test_task_rejects_non_dbt_types(self) -> None:
        with self.assertRaises(ValueError):
            Spider2DbtTask.from_mapping({"instance_id": "x", "instruction": "do work", "type": "SQL"})

    def test_provider_group_switch_is_an_infrastructure_failure(self) -> None:
        self.assertTrue(_is_infrastructure_failure("HTTP 403: model is not available in this group"))
        self.assertTrue(_is_infrastructure_failure("DBT project-action model error 524: service temporarily unavailable"))
        self.assertTrue(_is_infrastructure_failure('DBT project-action model error 400: {"code":"upstream_error"}'))
        self.assertTrue(_is_infrastructure_failure("DBT project-action model error 400: 上游服务暂时不可用"))
        self.assertTrue(_is_infrastructure_failure("codex CLI reported provider temporarily unavailable"))
        self.assertFalse(_is_infrastructure_failure("Command ['codex'] timed out after 600.0 seconds"))
        self.assertFalse(_is_infrastructure_failure("Command '[''codex'', ''exec'']' timed out after 600.0 seconds"))
        self.assertFalse(_is_infrastructure_failure("Our DBT agent exhausted 48 turns without finish."))

    def test_cli_provider_diagnostic_is_not_treated_as_a_submission(self) -> None:
        self.assertTrue(_cli_reported_provider_fault("AI provider temporarily unavailable"))
        self.assertFalse(_cli_reported_provider_fault("DBT_FINAL: models/answer.sql"))

    def test_bridge_step_budget_hard_stops_before_request_21(self) -> None:
        registry = StepBudgetRegistry()
        token = "tf-eval-v1-20-" + "a" * 32
        reservations = [registry.reserve(token) for _ in range(21)]
        self.assertTrue(all(item and item["allowed"] for item in reservations[:20]))
        self.assertFalse(reservations[20]["allowed"])
        self.assertEqual(20, registry.status(token)["used"])
        self.assertEqual(1, registry.status(token)["blocked"])
        self.assertTrue(reservations[15]["final_phase"])

    def test_non_evaluation_key_does_not_enable_bridge_budget(self) -> None:
        registry = StepBudgetRegistry()
        self.assertIsNone(registry.reserve("provider-secret"))
        self.assertEqual({"enabled": False}, registry.status("provider-secret"))

    def test_final_budget_request_requires_immediate_edit(self) -> None:
        payload = {"messages": [{"role": "user", "content": "task"}]}
        apply_final_phase_guidance(
            payload,
            {"used": 20, "limit": 20, "remaining": 0, "final_phase": True},
        )
        reminder = payload["messages"][-1]["content"]
        self.assertIn("FINAL evaluation model request 20/20", reminder)
        self.assertIn("editing tool now", reminder)

    def test_preflight_validates_public_project_without_reading_gold(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = self._make_root(directory)
            report = run_preflight(spider2_dbt_root=root, dbt_executable=sys.executable)
            self.assertEqual(1, report.task_count)
            self.assertTrue(report.checks["task_metadata_present"])
            self.assertTrue(report.checks["scorer_gold_present"])
            self.assertTrue(report.checks["dbt_available"])
            self.assertTrue(report.passed)

    def test_missing_database_is_reported_without_hiding_runnable_tasks(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = self._make_root(directory)
            (root / "examples" / "demo002").mkdir()
            (root / "examples" / "demo002" / "dbt_project.yml").write_text("name: demo2\n", encoding="utf-8")
            (root / "examples" / "demo002" / "profiles.yml").write_text("demo2: {}\n", encoding="utf-8")
            with (root / "examples" / "spider2-dbt.jsonl").open("a", encoding="utf-8") as handle:
                handle.write(json.dumps({"instance_id": "demo002", "instruction": "Build another model.", "type": "DBT"}) + "\n")
            report = run_preflight(spider2_dbt_root=root, dbt_executable=sys.executable)
            self.assertTrue(report.passed)
            self.assertEqual(["demo001"], report.local_task_ids)
            self.assertEqual(1, len(report.warnings))
            strict = run_preflight(
                spider2_dbt_root=root, dbt_executable=sys.executable, require_local_database=True
            )
            self.assertFalse(strict.passed)

    def test_task_loader_rejects_duplicate_public_ids(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "tasks.jsonl"
            row = {"instance_id": "x", "instruction": "do work", "type": "DBT"}
            path.write_text(json.dumps(row) + "\n" + json.dumps(row) + "\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                load_tasks(path)

    def test_workspace_is_task_scoped_and_excludes_scorer_gold(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = self._make_root(directory)
            public_package = root / "examples" / "demo001" / "dbt_packages" / "public_dependency"
            public_package.mkdir(parents=True)
            (public_package / "model.sql").write_text("select 1\n", encoding="utf-8")
            (root / "evaluation_suite" / "gold" / "secret.sql").write_text("SELECT hidden", encoding="utf-8")
            task = Spider2DbtTask("demo001", "Build the model.", "DBT")
            workspace = materialize_public_workspace(
                task, spider2_dbt_root=root, workspace=Path(directory) / "workspace"
            )
            self.assertTrue((workspace / "TASK.md").is_file())
            self.assertTrue((workspace / "demo.duckdb").is_file())
            self.assertTrue((workspace / "dbt_packages" / "public_dependency" / "model.sql").is_file())
            self.assertFalse(any(path.name == "secret.sql" for path in workspace.rglob("*")))

    def test_baseline_parse_failure_does_not_become_an_environment_failure(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = self._make_root(directory)
            report = run_preflight(spider2_dbt_root=root, dbt_executable=sys.executable, parse_count=1)
            # Python is intentionally not a dbt executable. This emulates an
            # incomplete benchmark project while keeping the resource checks valid.
            self.assertTrue(report.passed)
            self.assertEqual([], report.parsed_tasks)
            self.assertEqual(1, len(report.baseline_parse_failures))

    def test_run_writes_a_resumable_task_isolated_submission(self) -> None:
        class FakeGenerator:
            backend_name = "our"
            model = "fake"
            runtime_metadata = {"adapter": "FakeGenerator"}

            def __init__(self) -> None:
                self.calls = 0

            def run(self, task: Spider2DbtTask, *, workspace: Path):
                self.calls += 1
                answer = workspace / "models" / "answer.sql"
                answer.parent.mkdir(parents=True, exist_ok=True)
                answer.write_text("select 1 as answer\n", encoding="utf-8")
                (workspace / "demo.duckdb").write_bytes(b"Updated DuckDB")
                return "models/answer.sql", {"input_tokens": 3, "output_tokens": 2, "cached_input_tokens": 1}, []

        with tempfile.TemporaryDirectory() as directory:
            root = self._make_root(directory)
            generator = FakeGenerator()
            output = Path(directory) / "records.jsonl"
            submission = Path(directory) / "submission"
            first = run_tasks(
                data_path=root / "examples" / "spider2-dbt.jsonl", spider2_dbt_root=root,
                task_ids=["demo001"], generator=generator, output_path=output,
                run_id="smoke", submission_dir=submission,
            )
            second = run_tasks(
                data_path=root / "examples" / "spider2-dbt.jsonl", spider2_dbt_root=root,
                task_ids=["demo001"], generator=generator, output_path=output,
                run_id="smoke", submission_dir=submission, resume=True,
            )
            self.assertEqual(1, generator.calls)
            self.assertEqual("demo.duckdb", first[0].answer_or_path)
            self.assertEqual(first[0].to_dict(), second[0].to_dict())
            self.assertTrue((submission / "demo001" / "demo.duckdb").is_file())

    def test_task_unavailable_marker_is_an_agent_failure(self) -> None:
        class UnavailableGenerator:
            backend_name = "codex"
            model = "fake"
            runtime_metadata = {"adapter": "UnavailableGenerator"}

            def run(self, task: Spider2DbtTask, *, workspace: Path):
                return "TASK_UNAVAILABLE_NO_SHELL_ACCESS", {"input_tokens": 0, "output_tokens": 0, "cached_input_tokens": 0}, []

        with tempfile.TemporaryDirectory() as directory:
            root = self._make_root(directory)
            records = run_tasks(
                data_path=root / "examples" / "spider2-dbt.jsonl", spider2_dbt_root=root,
                task_ids=["demo001"], generator=UnavailableGenerator(), output_path=Path(directory) / "records.jsonl",
                run_id="smoke", submission_dir=Path(directory) / "submission",
            )
            self.assertEqual("agent_failure", records[0].error_class)
            self.assertIn("workspace was unavailable", records[0].error or "")

    def test_unchanged_workspace_is_not_submitted_as_a_delivery(self) -> None:
        class NoChangeGenerator:
            backend_name = "claude-code"
            model = "fake"
            runtime_metadata = {"adapter": "NoChangeGenerator"}

            def run(self, task: Spider2DbtTask, *, workspace: Path):
                return "", {"input_tokens": 0, "output_tokens": 0, "cached_input_tokens": 0}, []

        with tempfile.TemporaryDirectory() as directory:
            root = self._make_root(directory)
            records = run_tasks(
                data_path=root / "examples" / "spider2-dbt.jsonl", spider2_dbt_root=root,
                task_ids=["demo001"], generator=NoChangeGenerator(), output_path=Path(directory) / "records.jsonl",
                run_id="smoke", submission_dir=Path(directory) / "submission",
            )
            self.assertEqual("agent_failure", records[0].error_class)
            self.assertIn("without changing", records[0].error or "")

    def test_budget_exhaustion_materializes_existing_edit_once(self) -> None:
        class ExhaustedGenerator:
            backend_name = "our"
            model = "fake"
            dbt_executable = "dbt"
            runtime_metadata = {"adapter": "ExhaustedGenerator"}

            def run(self, task: Spider2DbtTask, *, workspace: Path):
                model = workspace / "models" / "answer.sql"
                model.parent.mkdir(exist_ok=True)
                model.write_text("select 1\n", encoding="utf-8")
                self.runtime_metadata["step_budget_exhausted"] = True
                return "", {"input_tokens": 10, "output_tokens": 2, "cached_input_tokens": 0}, []

        def materialize(command, **kwargs):
            Path(kwargs["cwd"], "demo.duckdb").write_bytes(b"Materialized DuckDB")
            return Mock(returncode=0, stdout="ok", stderr="")

        with tempfile.TemporaryDirectory() as directory:
            root = self._make_root(directory)
            with patch("tableflow_bench.extraction.spider2_dbt.runner.subprocess.run", side_effect=materialize) as run:
                records = run_tasks(
                    data_path=root / "examples" / "spider2-dbt.jsonl",
                    spider2_dbt_root=root,
                    task_ids=["demo001"],
                    generator=ExhaustedGenerator(),
                    output_path=Path(directory) / "records.jsonl",
                    run_id="smoke",
                    submission_dir=Path(directory) / "submission",
                )
            self.assertEqual(1, run.call_count)
            self.assertEqual("demo.duckdb", records[0].answer_or_path)
            self.assertIn("demo.duckdb", records[0].changed_files)
            self.assertTrue(records[0].metadata["harness_finalization"]["success"])

    def test_budget_exhaustion_without_edits_remains_agent_failure(self) -> None:
        class ExhaustedGenerator:
            backend_name = "codex"
            model = "fake"
            dbt_executable = "dbt"
            runtime_metadata = {"adapter": "ExhaustedGenerator"}

            def run(self, task: Spider2DbtTask, *, workspace: Path):
                self.runtime_metadata["step_budget_exhausted"] = True
                return "", {"input_tokens": 0, "output_tokens": 0, "cached_input_tokens": 0}, []

        with tempfile.TemporaryDirectory() as directory:
            root = self._make_root(directory)
            records = run_tasks(
                data_path=root / "examples" / "spider2-dbt.jsonl",
                spider2_dbt_root=root,
                task_ids=["demo001"],
                generator=ExhaustedGenerator(),
                output_path=Path(directory) / "records.jsonl",
                run_id="smoke",
                submission_dir=Path(directory) / "submission",
            )
            self.assertEqual("agent_failure", records[0].error_class)
            self.assertEqual("no_materializable_agent_edit", records[0].metadata["harness_finalization"]["reason"])

    def test_sql_edit_without_materialized_database_is_not_a_delivery(self) -> None:
        class SourceOnlyGenerator:
            backend_name = "claude-code"
            model = "fake"
            runtime_metadata = {"adapter": "SourceOnlyGenerator"}

            def run(self, task: Spider2DbtTask, *, workspace: Path):
                model = workspace / "models" / "answer.sql"
                model.parent.mkdir(exist_ok=True)
                model.write_text("select 1\n", encoding="utf-8")
                return "models/answer.sql", {"input_tokens": 1, "output_tokens": 1, "cached_input_tokens": 0}, []

        with tempfile.TemporaryDirectory() as directory:
            root = self._make_root(directory)
            with patch(
                "tableflow_bench.extraction.spider2_dbt.runner.subprocess.run",
                return_value=Mock(returncode=1, stdout="", stderr="compile failed"),
            ):
                records = run_tasks(
                    data_path=root / "examples" / "spider2-dbt.jsonl",
                    spider2_dbt_root=root,
                    task_ids=["demo001"],
                    generator=SourceOnlyGenerator(),
                    output_path=Path(directory) / "records.jsonl",
                    run_id="smoke",
                    submission_dir=Path(directory) / "submission",
                )
            self.assertEqual("agent_failure", records[0].error_class)
            self.assertIn("did not materialize", records[0].error or "")
            self.assertEqual(
                "agent_exit_without_candidate",
                records[0].metadata["harness_finalization"]["trigger"],
            )

    def test_early_exit_materializes_existing_edit_once(self) -> None:
        class EarlyExitGenerator:
            backend_name = "claude-code"
            model = "fake"
            dbt_executable = "dbt"
            runtime_metadata = {"adapter": "EarlyExitGenerator"}

            def run(self, task: Spider2DbtTask, *, workspace: Path):
                model = workspace / "models" / "answer.sql"
                model.parent.mkdir(exist_ok=True)
                model.write_text("select 1\n", encoding="utf-8")
                return "models/answer.sql", {"input_tokens": 1, "output_tokens": 1, "cached_input_tokens": 0}, []

        def materialize(command, **kwargs):
            Path(kwargs["cwd"], "demo.duckdb").write_bytes(b"Materialized DuckDB")
            return Mock(returncode=0, stdout="ok", stderr="")

        with tempfile.TemporaryDirectory() as directory:
            root = self._make_root(directory)
            with patch("tableflow_bench.extraction.spider2_dbt.runner.subprocess.run", side_effect=materialize) as run:
                records = run_tasks(
                    data_path=root / "examples" / "spider2-dbt.jsonl",
                    spider2_dbt_root=root,
                    task_ids=["demo001"],
                    generator=EarlyExitGenerator(),
                    output_path=Path(directory) / "records.jsonl",
                    run_id="smoke",
                    submission_dir=Path(directory) / "submission",
                )
            self.assertEqual(1, run.call_count)
            self.assertEqual("demo.duckdb", records[0].answer_or_path)
            self.assertEqual(
                "agent_exit_without_candidate",
                records[0].metadata["harness_finalization"]["trigger"],
            )

    def test_early_exit_syncs_changed_dependencies_before_materializing(self) -> None:
        class DependencyGenerator:
            backend_name = "claude-code"
            model = "fake"
            dbt_executable = "dbt"
            runtime_metadata = {"adapter": "DependencyGenerator"}

            def run(self, task: Spider2DbtTask, *, workspace: Path):
                model = workspace / "models" / "answer.sql"
                model.parent.mkdir(exist_ok=True)
                model.write_text("select 1\n", encoding="utf-8")
                (workspace / "packages.yml").write_text("packages: []\n", encoding="utf-8")
                return "models/answer.sql", {"input_tokens": 1, "output_tokens": 1, "cached_input_tokens": 0}, []

        commands: list[str] = []

        def materialize(command, **kwargs):
            commands.append(command[1])
            if command[1] == "run":
                Path(kwargs["cwd"], "demo.duckdb").write_bytes(b"Materialized DuckDB")
            return Mock(returncode=0, stdout="ok", stderr="")

        with tempfile.TemporaryDirectory() as directory:
            root = self._make_root(directory)
            with patch("tableflow_bench.extraction.spider2_dbt.runner.subprocess.run", side_effect=materialize):
                records = run_tasks(
                    data_path=root / "examples" / "spider2-dbt.jsonl",
                    spider2_dbt_root=root,
                    task_ids=["demo001"],
                    generator=DependencyGenerator(),
                    output_path=Path(directory) / "records.jsonl",
                    run_id="smoke",
                    submission_dir=Path(directory) / "submission",
                )
            self.assertEqual(["deps", "run"], commands)
            self.assertEqual("demo.duckdb", records[0].answer_or_path)
            self.assertTrue(records[0].metadata["harness_finalization"]["dependency_sync"]["success"])

    def test_resume_caps_infrastructure_retries(self) -> None:
        class FailingGenerator:
            backend_name = "our"
            model = "fake"
            runtime_metadata = {"adapter": "FailingGenerator"}

            def __init__(self) -> None:
                self.calls = 0

            def run(self, task: Spider2DbtTask, *, workspace: Path):
                self.calls += 1
                raise RuntimeError("model connection timeout")

        with tempfile.TemporaryDirectory() as directory:
            root = self._make_root(directory)
            generator = FailingGenerator()
            output = Path(directory) / "records.jsonl"
            submission = Path(directory) / "submission"
            arguments = {
                "data_path": root / "examples" / "spider2-dbt.jsonl",
                "spider2_dbt_root": root,
                "task_ids": ["demo001"],
                "generator": generator,
                "output_path": output,
                "run_id": "smoke",
                "submission_dir": submission,
                "resume": True,
                "max_infra_retries": 2,
            }
            for _ in range(4):
                records = run_tasks(**arguments)

            self.assertEqual(3, generator.calls)
            self.assertEqual("infra_failure", records[0].error_class)
            self.assertEqual(3, len(output.read_text(encoding="utf-8").splitlines()))

    def test_failure_record_preserves_usage_accumulated_before_exception(self) -> None:
        class FailingGenerator:
            backend_name = "our"
            model = "fake"
            runtime_metadata = {"adapter": "FailingGenerator"}

            def run(self, task: Spider2DbtTask, *, workspace: Path):
                self.runtime_metadata["last_usage"] = {
                    "input_tokens": 120,
                    "output_tokens": 30,
                    "cached_input_tokens": 20,
                }
                raise RuntimeError("agent exhausted its step budget")

        with tempfile.TemporaryDirectory() as directory:
            root = self._make_root(directory)
            records = run_tasks(
                data_path=root / "examples" / "spider2-dbt.jsonl", spider2_dbt_root=root,
                task_ids=["demo001"], generator=FailingGenerator(), output_path=Path(directory) / "records.jsonl",
                run_id="smoke", submission_dir=Path(directory) / "submission",
            )
            self.assertEqual((120, 30, 20), (
                records[0].input_tokens, records[0].output_tokens, records[0].cached_input_tokens,
            ))

    def test_usage_ledger_records_success_and_estimated_cost(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            ledger = Path(directory) / "usage.jsonl"
            environment = {
                "TABLEFLOW_USAGE_LEDGER": str(ledger),
                "TABLEFLOW_USAGE_COMPONENT": "test-forwarder",
                "TABLEFLOW_INPUT_PRICE_PER_M": "3",
                "TABLEFLOW_OUTPUT_PRICE_PER_M": "9",
                "TABLEFLOW_CACHED_INPUT_PRICE_PER_M": "3",
                "TABLEFLOW_PRICE_MULTIPLIER": "0.65",
            }
            with patch.dict("os.environ", environment, clear=False):
                append_usage_event(
                    model="deepseek-v4-flash", status=200,
                    payload={"id": "request-1", "usage": {"prompt_tokens": 1000, "completion_tokens": 100}},
                    elapsed_ms=12.5,
                )
            event = json.loads(ledger.read_text(encoding="utf-8"))
            self.assertEqual("request-1", event["request_id"])
            self.assertEqual("test-forwarder", event["component"])
            self.assertAlmostEqual(0.002535, event["estimated_cost_usd"])

    def test_submission_metadata_contains_only_scorable_records(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            destination = write_submission_metadata(
                [
                    DbtRunRecord("our", "model", "run", "task_ok", 1.0, answer_or_path="models/a.sql", answer_type="file"),
                    DbtRunRecord("our", "model", "run", "task_error", 1.0, error_class="infra_failure"),
                    DbtRunRecord("our", "model", "run", "task_empty", 1.0),
                ],
                directory,
            )
            rows = [json.loads(line) for line in destination.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(rows, [{"instance_id": "task_ok", "answer_or_path": "models/a.sql", "answer_type": "file"}])

    def test_submission_metadata_merges_resumable_single_task_writes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            write_submission_metadata(
                [DbtRunRecord("our", "model", "run", "task_one", 1.0, answer_or_path="one.duckdb", answer_type="file")],
                directory,
            )
            destination = write_submission_metadata(
                [DbtRunRecord("our", "model", "run", "task_two", 1.0, answer_or_path="two.duckdb", answer_type="file")],
                directory,
            )
            rows = [json.loads(line) for line in destination.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(
                rows,
                [
                    {"instance_id": "task_one", "answer_or_path": "one.duckdb", "answer_type": "file"},
                    {"instance_id": "task_two", "answer_or_path": "two.duckdb", "answer_type": "file"},
                ],
            )

    def test_runtime_build_files_do_not_count_as_agent_edits(self) -> None:
        class FakeGenerator:
            backend_name = "our"
            model = "fake"
            runtime_metadata = {"adapter": "FakeGenerator"}

            def run(self, task: Spider2DbtTask, *, workspace: Path):
                (workspace / "target").mkdir()
                (workspace / "target" / "manifest.json").write_text("{}", encoding="utf-8")
                model = workspace / "models" / "answer.sql"
                model.parent.mkdir(exist_ok=True)
                model.write_text("select 1\n", encoding="utf-8")
                return "models/answer.sql", {"input_tokens": 0, "output_tokens": 0, "cached_input_tokens": 0}, []

        with tempfile.TemporaryDirectory() as directory:
            root = self._make_root(directory)
            records = run_tasks(
                data_path=root / "examples" / "spider2-dbt.jsonl", spider2_dbt_root=root,
                task_ids=["demo001"], generator=FakeGenerator(), output_path=Path(directory) / "records.jsonl",
                run_id="smoke", submission_dir=Path(directory) / "submission",
            )
            self.assertEqual(["models/answer.sql"], records[0].changed_files)

    def test_headless_generator_prompt_has_a_shared_tool_budget(self) -> None:
        generator = HeadlessDbtGenerator(
            backend_name="codex", executable=sys.executable, model="fake", command_args=(),
            api_base="http://provider.test/v1", api_key="test-key", max_turns=12,
        )
        with tempfile.TemporaryDirectory() as directory, patch("subprocess.Popen") as popen:
            process = Mock()
            process.communicate.return_value = ('{"result":"DBT_FINAL: models/a.sql"}\n', "")
            process.returncode = 0
            popen.return_value = process
            task = Spider2DbtTask("demo001", "Build the model.", "DBT")
            generator.run(task, workspace=Path(directory))
        prompt = process.communicate.call_args.args[0]
        self.assertIn("mandatory command budget is 12", prompt)
        self.assertIn("Start with TASK.md", prompt)
        self.assertIn("do not use web search", prompt)
        self.assertIn("Complete necessary inspection by command 4", prompt)
        self.assertIn("Do not inspect dbt_packages", prompt)
        self.assertIn("From command 9 onward, do not begin new exploration", prompt)
        self.assertIn("Reserve the final response for submission", prompt)

    def test_headless_generator_rejects_zero_exit_provider_diagnostic(self) -> None:
        generator = HeadlessDbtGenerator(
            backend_name="codex", executable=sys.executable, model="fake", command_args=(),
            api_base="http://provider.test/v1", api_key="test-key", max_turns=12,
        )
        with tempfile.TemporaryDirectory() as directory, patch("subprocess.Popen") as popen:
            process = Mock()
            process.communicate.return_value = ('{"result":"AI provider temporarily unavailable"}\n', "")
            process.returncode = 0
            popen.return_value = process
            task = Spider2DbtTask("demo001", "Build the model.", "DBT")
            with self.assertRaisesRegex(RuntimeError, "provider temporarily unavailable"):
                generator.run(task, workspace=Path(directory))

    def test_native_tools_agent_uses_provider_tools_and_preserves_usage(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = self._make_root(directory)
            task = Spider2DbtTask("demo001", "Build the model.", "DBT")
            workspace = materialize_public_workspace(
                task, spider2_dbt_root=root, workspace=Path(directory) / "workspace"
            )
            read_call = {
                "id": "tool_read",
                "type": "function",
                "function": {"name": "read_file", "arguments": json.dumps({"path": "TASK.md"})},
            }
            responses = [
                Mock(
                    status_code=200,
                    text="",
                    json=Mock(
                        return_value={
                            "choices": [{"message": {"role": "assistant", "content": "", "tool_calls": [read_call]}}],
                            "usage": {"prompt_tokens": 5, "completion_tokens": 2},
                        }
                    ),
                ),
                Mock(
                    status_code=200,
                    text="",
                    json=Mock(
                        return_value={
                            "choices": [{"message": {"role": "assistant", "tool_calls": [{
                                "id": "tool_finish",
                                "type": "function",
                                "function": {"name": "finish", "arguments": json.dumps({"path": "models/answer.sql"})},
                            }]}}],
                            "usage": {"prompt_tokens": 7, "completion_tokens": 3},
                        }
                    ),
                ),
            ]
            generator = OurDbtGenerator(
                model="test-model", api_base="http://provider.test/v1", api_key="test-key",
                dbt_executable=sys.executable, max_turns=4, agent_mode="native_tools",
            )
            with patch("tableflow_bench.extraction.spider2_dbt.runner.requests.post", side_effect=responses) as request:
                answer, usage, history = generator.run(task, workspace=workspace)
            self.assertEqual("models/answer.sql", answer)
            self.assertEqual({"input_tokens": 12, "output_tokens": 5, "cached_input_tokens": 0}, usage)
            self.assertEqual(["read_file"], [event["action"] for event in history])
            first_request = request.call_args_list[0].kwargs["json"]
            self.assertIn("tools", first_request)
            self.assertNotIn("response_format", first_request)

    def test_project_action_connection_errors_are_classified_for_resumption(self) -> None:
        generator = OurDbtGenerator(
            model="test-model", api_base="http://provider.test/v1", api_key="test-key",
            dbt_executable=sys.executable, agent_mode="project_actions", transport_retries=0,
        )
        with patch(
            "tableflow_bench.extraction.spider2_dbt.runner.requests.post",
            side_effect=requests.Timeout("gateway read timed out"),
        ):
            with self.assertRaisesRegex(RuntimeError, "connection failure"):
                generator._request_action(
                    [{"role": "user", "content": "test"}],
                    {"finish"},
                    provider_json_mode=False,
                )

    def test_project_actions_retries_connect_timeout_but_not_read_timeout(self) -> None:
        generator = OurDbtGenerator(
            model="test-model", api_base="http://provider.test/v1", api_key="test-key",
            dbt_executable=sys.executable, agent_mode="project_actions", transport_retries=1,
        )
        valid = Mock(
            status_code=200,
            text="",
            json=Mock(return_value={
                "choices": [{"message": {"content": '{"action":"finish","arguments":{"path":"models/a.sql"}}'}}],
                "usage": {},
            }),
        )
        with patch(
            "tableflow_bench.extraction.spider2_dbt.runner.requests.post",
            side_effect=[requests.ConnectTimeout("connect timed out"), valid],
        ) as request:
            action, _usage = generator._request_action(
                [{"role": "user", "content": "test"}], {"finish"}, provider_json_mode=False
            )
        self.assertEqual("finish", action["action"])
        self.assertEqual(2, request.call_count)

        with patch(
            "tableflow_bench.extraction.spider2_dbt.runner.requests.post",
            side_effect=requests.ReadTimeout("read timed out"),
        ) as request:
            with self.assertRaisesRegex(RuntimeError, "connection failure"):
                generator._request_action(
                    [{"role": "user", "content": "test"}], {"finish"}, provider_json_mode=False
                )
        self.assertEqual(1, request.call_count)

    def test_project_actions_retries_a_transient_provider_error_in_place(self) -> None:
        generator = OurDbtGenerator(
            model="test-model", api_base="http://provider.test/v1", api_key="test-key",
            dbt_executable=sys.executable, agent_mode="project_actions", transport_retries=2,
        )
        overloaded = Mock(status_code=503, text="system cpu overloaded")
        valid = Mock(
            status_code=200,
            text="",
            json=Mock(return_value={
                "choices": [{"message": {"role": "assistant", "content": '{"action":"finish","arguments":{"path":"models/a.sql"}}'}}],
                "usage": {"prompt_tokens": 4, "completion_tokens": 2},
            }),
        )
        with patch(
            "tableflow_bench.extraction.spider2_dbt.runner.requests.post",
            side_effect=[overloaded, valid],
        ) as request, patch("tableflow_bench.extraction.spider2_dbt.runner.time.sleep") as sleep:
            decision, usage = generator._request_action(
                [{"role": "user", "content": "test"}], {"finish"}, provider_json_mode=False
            )
        self.assertEqual("finish", decision["action"])
        self.assertEqual({"input_tokens": 4, "output_tokens": 2, "cached_input_tokens": 0}, usage)
        self.assertEqual(2, request.call_count)
        sleep.assert_called_once_with(1)
        self.assertEqual(1, generator.runtime_metadata["transport_retry_count"])

    def test_project_actions_retries_only_a_malformed_protocol_response(self) -> None:
        generator = OurDbtGenerator(
            model="test-model", api_base="http://provider.test/v1", api_key="test-key",
            dbt_executable=sys.executable, agent_mode="project_actions",
        )
        blank = Mock(
            status_code=200,
            text="",
            json=Mock(return_value={"choices": [{"message": {"role": "assistant", "content": ""}}], "usage": {"prompt_tokens": 3, "completion_tokens": 1}}),
        )
        valid = Mock(
            status_code=200,
            text="",
            json=Mock(return_value={"choices": [{"message": {"role": "assistant", "content": '{"action":"finish","arguments":{"path":"models/a.sql"}}'}}], "usage": {"prompt_tokens": 4, "completion_tokens": 2}}),
        )
        messages = [{"role": "user", "content": "test"}]
        with patch("tableflow_bench.extraction.spider2_dbt.runner.requests.post", side_effect=[blank, valid]):
            decision, usage = generator._request_action(
                messages, {"finish"}, provider_json_mode=False, format_retries=1
            )
        self.assertEqual({"action": "finish", "arguments": {"path": "models/a.sql"}}, decision)
        self.assertEqual({"input_tokens": 7, "output_tokens": 3, "cached_input_tokens": 0}, usage)
        self.assertIn("Protocol retry", messages[-1]["content"])

    def test_project_actions_requests_provider_json_mode(self) -> None:
        generator = OurDbtGenerator(
            model="test-model", api_base="http://provider.test/v1", api_key="test-key",
            dbt_executable=sys.executable, max_turns=1, completion_grace_turns=0,
            agent_mode="project_actions",
        )
        task = Spider2DbtTask(instance_id="demo001", instruction="Complete the model.", task_type="DBT")
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            (workspace / "TASK.md").write_text("Complete the model.", encoding="utf-8")
            (workspace / "dbt_project.yml").write_text("name: demo", encoding="utf-8")
            request_kwargs: list[dict[str, object]] = []

            def request_action(*_args: object, **kwargs: object) -> tuple[dict[str, object], dict[str, int]]:
                request_kwargs.append(dict(kwargs))
                return ({"action": "read_file", "arguments": {"path": "TASK.md"}}, {})

            with patch.object(generator, "_request_action", side_effect=request_action):
                answer, _usage, history = generator.run(task, workspace=workspace)
            self.assertEqual("", answer)
            self.assertEqual(1, len(history))
            self.assertTrue(generator.runtime_metadata["step_budget_exhausted"])
            self.assertEqual(1, len(request_kwargs))
            self.assertTrue(request_kwargs[0]["provider_json_mode"])

    def test_project_actions_can_query_duckdb_read_only(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = self._make_root(directory)
            database = root / "examples" / "demo001" / "demo.duckdb"
            database.unlink()
            connection = duckdb.connect(str(database))
            connection.execute("create table source_values as select 1 as value union all select 2")
            connection.close()
            task = Spider2DbtTask("demo001", "Build the model.", "DBT")
            workspace = materialize_public_workspace(
                task, spider2_dbt_root=root, workspace=Path(directory) / "workspace"
            )
            result = OurDbtGenerator._query_duckdb(
                workspace, {"sql": "select * from source_values order by value", "limit": 10}
            )
            self.assertEqual(["value"], result["columns"])
            self.assertEqual([[1], [2]], result["rows"])
            with self.assertRaisesRegex(ValueError, "read-only"):
                OurDbtGenerator._query_duckdb(workspace, {"sql": "drop table source_values"})

    def test_project_actions_returns_duckdb_query_errors_to_the_agent(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = self._make_root(directory)
            database = root / "examples" / "demo001" / "demo.duckdb"
            database.unlink()
            connection = duckdb.connect(str(database))
            connection.execute("create table source_values as select 1 as value")
            connection.close()
            task = Spider2DbtTask("demo001", "Build the model.", "DBT")
            workspace = materialize_public_workspace(
                task, spider2_dbt_root=root, workspace=Path(directory) / "workspace"
            )
            generator = OurDbtGenerator(
                model="test-model", api_base="http://provider.test/v1", api_key="test-key",
                dbt_executable=sys.executable, max_turns=4, agent_mode="project_actions",
            )
            decisions = [
                ({"action": "query_duckdb", "arguments": {"sql": "select missing_column from source_values"}}, {}),
                ({"action": "write_file", "arguments": {"path": "models/answer.sql", "content": "select 1"}}, {}),
                ({"action": "run_dbt", "arguments": {"command": "run"}}, {}),
                ({"action": "finish", "arguments": {"path": "models/answer.sql"}}, {}),
            ]
            generator._request_action = Mock(side_effect=decisions)
            generator._run_dbt = Mock(return_value={"success": True, "validation_success": True})
            answer, _, history = generator.run(task, workspace=workspace)
            self.assertEqual("models/answer.sql", answer)
            self.assertFalse(history[0]["response"]["success"])
            self.assertIn("missing_column", history[0]["response"]["error"])

    def test_run_dbt_uses_utf8_and_allows_clean(self) -> None:
        generator = OurDbtGenerator(
            model="test-model", api_base="http://provider.test/v1", api_key="test-key",
            dbt_executable=sys.executable, max_turns=4, agent_mode="project_actions",
        )
        completed = Mock(returncode=0, stdout="Cleaned", stderr="")
        with tempfile.TemporaryDirectory() as directory, patch("subprocess.run", return_value=completed) as run:
            result = generator._run_dbt(Path(directory), {"command": "clean"})
        self.assertTrue(result["success"])
        self.assertEqual("1", run.call_args.kwargs["env"]["PYTHONUTF8"])
        self.assertEqual("utf-8", run.call_args.kwargs["env"]["PYTHONIOENCODING"])

    def test_project_actions_grants_bounded_validation_grace_after_sql_edit(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = self._make_root(directory)
            task = Spider2DbtTask("demo001", "Build the model.", "DBT")
            workspace = materialize_public_workspace(
                task, spider2_dbt_root=root, workspace=Path(directory) / "workspace"
            )
            generator = OurDbtGenerator(
                model="test-model", api_base="http://provider.test/v1", api_key="test-key",
                dbt_executable=sys.executable, max_turns=2, completion_grace_turns=2,
                agent_mode="project_actions",
            )
            decisions = [
                ({"action": "read_file", "arguments": {"path": "TASK.md"}}, {}),
                ({"action": "write_file", "arguments": {"path": "models/answer.sql", "content": "select 1"}}, {}),
                ({"action": "run_dbt", "arguments": {"command": "run"}}, {}),
                ({"action": "finish", "arguments": {"path": "models/answer.sql"}}, {}),
            ]
            generator._request_action = Mock(side_effect=decisions)
            generator._run_dbt = Mock(return_value={"success": True, "validation_success": True})
            answer, _, history = generator.run(task, workspace=workspace)
            self.assertEqual("models/answer.sql", answer)
            self.assertEqual(3, len(history))

    def test_repeated_dbt_command_is_allowed_after_a_project_edit(self) -> None:
        arguments = {"command": "run", "options": ["--select", "answer"]}
        history = [
            {"step": 1, "action": "run_dbt", "arguments": arguments, "response": {"success": False}},
        ]
        self.assertTrue(OurDbtGenerator._is_redundant_dbt_command(history, arguments))
        history.append(
            {
                "step": 2,
                "action": "write_file",
                "arguments": {"path": "models/answer.sql"},
                "response": {"success": True},
            }
        )
        self.assertFalse(OurDbtGenerator._is_redundant_dbt_command(history, arguments))
        history.append({"step": 3, "action": "run_dbt", "arguments": arguments, "response": {"success": True}})
        self.assertTrue(OurDbtGenerator._is_redundant_dbt_command(history, arguments))

    def test_project_actions_rejects_document_only_finish(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = self._make_root(directory)
            task = Spider2DbtTask("demo001", "Build the model.", "DBT")
            workspace = materialize_public_workspace(
                task, spider2_dbt_root=root, workspace=Path(directory) / "workspace"
            )
            generator = OurDbtGenerator(
                model="test-model", api_base="http://provider.test/v1", api_key="test-key",
                dbt_executable=sys.executable, max_turns=6, agent_mode="project_actions",
            )
            decisions = [
                ({"action": "write_file", "arguments": {"path": "models/answer.md", "content": "description"}}, {}),
                ({"action": "finish", "arguments": {"path": "models/answer.md"}}, {}),
                ({"action": "write_file", "arguments": {"path": "models/answer.sql", "content": "select 1 as answer"}}, {}),
                ({"action": "run_dbt", "arguments": {"command": "run", "options": ["--select", "answer"]}}, {}),
                ({"action": "finish", "arguments": {"path": "models/answer.sql"}}, {}),
            ]
            with patch.object(generator, "_request_action", side_effect=decisions), patch.object(
                generator,
                "_run_dbt",
                return_value={"success": True, "validation_success": True, "returncode": 0, "output": "PASS=1"},
            ):
                answer, _, history = generator.run(task, workspace=workspace)
            self.assertEqual("models/answer.sql", answer)
            rejected = [event for event in history if event["action"] == "finish"]
            self.assertEqual(1, len(rejected))
            self.assertFalse(rejected[0]["response"]["success"])
