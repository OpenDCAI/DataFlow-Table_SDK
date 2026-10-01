"""Offline tests for Spider 2.0-Lite preparation safeguards."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from tableflow_bench.extraction.spider2.models import SpiderTask, dialect_for_instance
from tableflow_bench.extraction.spider2.execution import execute_tasks
from tableflow_bench.extraction.spider2.preflight import run_preflight
from tableflow_bench.extraction.spider2.resources import build_compact_context, materialize_public_workspace
from tableflow_bench.extraction.spider2.runner import (
    _parse_cli_sql,
    load_manifest_task_ids,
    run_tasks,
)
from tableflow_bench.extraction.spider2.sampling import (
    create_filtered_manifest,
    create_manifest,
    load_tasks,
    write_manifest,
)
from tableflow_bench.extraction.spider2.summary import summarize_replicates


class Spider2PreparationTests(unittest.TestCase):
    def test_dialect_uses_public_identifier_only(self) -> None:
        self.assertEqual("bigquery", dialect_for_instance("bq011"))
        self.assertEqual("bigquery", dialect_for_instance("ga001"))
        self.assertEqual("sqlite", dialect_for_instance("local002"))
        self.assertEqual("snowflake", dialect_for_instance("sf_bq029"))

    def test_manifest_is_deterministic_and_data_free(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            data_path = Path(directory) / "tasks.jsonl"
            data_path.write_text(
                "\n".join(
                    json.dumps(row)
                    for row in [
                        {"instance_id": "bq001", "db": "demo", "question": "Q1", "external_knowledge": ""},
                        {"instance_id": "local001", "db": "demo", "question": "Q2", "external_knowledge": ""},
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            first = create_manifest(load_tasks(data_path), count=2, seed=7, dataset_path=data_path)
            second = create_manifest(load_tasks(data_path), count=2, seed=7, dataset_path=data_path)
            self.assertEqual(first.to_dict(), second.to_dict())
            self.assertNotIn("question", first.to_dict())
            self.assertEqual(2, first.requested_count)

    def test_filtered_manifest_uses_only_requested_dialects_and_quotas(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            data_path = Path(directory) / "tasks.jsonl"
            data_path.write_text(
                "\n".join(
                    json.dumps(row)
                    for row in [
                        {"instance_id": "bq001", "db": "a", "question": "Q", "external_knowledge": ""},
                        {"instance_id": "bq002", "db": "b", "question": "Q", "external_knowledge": ""},
                        {"instance_id": "local001", "db": "c", "question": "Q", "external_knowledge": ""},
                        {"instance_id": "sf001", "db": "d", "question": "Q", "external_knowledge": ""},
                    ]
                ) + "\n",
                encoding="utf-8",
            )
            manifest = create_filtered_manifest(
                load_tasks(data_path),
                dialects=["bigquery", "sqlite"],
                count=2,
                stratum_counts={"bigquery": 1, "sqlite": 1},
                seed=7,
                dataset_path=data_path,
            )
            self.assertEqual({"bigquery": 1, "sqlite": 1}, manifest.strata)
            self.assertEqual(2, manifest.requested_count)
            self.assertFalse(any(task_id.startswith("sf") for task_id in manifest.task_ids))

    def test_preflight_normalizes_public_resource_directory_name(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "spider2-lite"
            (root / "resource" / "databases" / "sqlite" / "DB_IMDB").mkdir(parents=True)
            (root / "resource" / "databases" / "sqlite" / "DB_IMDB" / "DDL.csv").write_text("table_name,ddl\n")
            (root / "resource" / "documents").mkdir(parents=True)
            (root / "evaluation_suite").mkdir(parents=True)
            (root / "evaluation_suite" / "evaluate.py").write_text(
                "# sqlite only\n"
                "def evaluate_single_exec_result_instance():\n"
                "    pass\n",
                encoding="utf-8",
            )
            sqlite_pack = root / "resource" / "databases" / "spider2-localdb"
            sqlite_pack.mkdir(parents=True)
            (sqlite_pack / "Db-IMDB.sqlite").write_bytes(b"")
            data = root / "tasks.jsonl"
            data.write_text(
                json.dumps({"instance_id": "local001", "db": "Db-IMDB", "question": "Q", "external_knowledge": ""}) + "\n",
                encoding="utf-8",
            )
            manifest = root / "manifest.json"
            manifest.write_text(json.dumps({"task_ids": ["local001"]}), encoding="utf-8")
            report = run_preflight(data_path=data, manifest_path=manifest, spider_root=root)
            self.assertTrue(report.checks["selected_public_schema_and_knowledge_present"])
            self.assertTrue(report.checks["sqlite_database_pack_present"])
            self.assertTrue(report.passed)

    def test_workspace_contains_public_files_but_never_evaluator_gold(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "spider2-lite"
            schema = root / "resource" / "databases" / "bigquery" / "demo"
            schema.mkdir(parents=True)
            (schema / "DDL.csv").write_text(
                "table_name,ddl\norders,CREATE TABLE orders (order_id INT64, amount NUMERIC)\n",
                encoding="utf-8",
            )
            documents = root / "resource" / "documents"
            documents.mkdir(parents=True)
            (documents / "metric.md").write_text("Amount is measured in USD.", encoding="utf-8")
            gold = root / "evaluation_suite" / "gold"
            gold.mkdir(parents=True)
            (gold / "secret.sql").write_text("SELECT hidden_answer", encoding="utf-8")
            task = SpiderTask("bq001", "demo", "sum amount by order", "metric.md")
            workspace = materialize_public_workspace(
                task, spider_root=root, workspace=Path(directory) / "workspace"
            )
            self.assertTrue((workspace / "schema" / "DDL.csv").is_file())
            self.assertTrue((workspace / "knowledge" / "metric.md").is_file())
            self.assertFalse(any("secret.sql" in str(path) for path in workspace.rglob("*")))
            context = build_compact_context(task, spider_root=root)
            self.assertIn("orders", context)
            self.assertNotIn("hidden_answer", context)

    def test_cli_parsing_accepts_claude_and_codex_final_message_shapes(self) -> None:
        claude_stdout = json.dumps(
            {"result": "```sql\nSELECT 1;\n```", "model": "claude-sonnet-5", "usage": {"input_tokens": 4, "output_tokens": 2}}
        )
        sql, usage, model = _parse_cli_sql(claude_stdout, input_includes_cached=False)
        self.assertEqual("SELECT 1;", sql)
        self.assertEqual("claude-sonnet-5", model)
        self.assertEqual({"input_tokens": 4, "output_tokens": 2, "cached_input_tokens": 0}, usage)
        codex_stdout = "\n".join(
            [
                json.dumps({"type": "thread.started", "thread_id": "x"}),
                json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "```sql\nSELECT * FROM t;\n```"}}),
            ]
        )
        sql, usage, model = _parse_cli_sql(codex_stdout, input_includes_cached=True)
        self.assertEqual("SELECT * FROM t;", sql)
        self.assertEqual("", model)
        self.assertEqual({"input_tokens": 0, "output_tokens": 0, "cached_input_tokens": 0}, usage)

    def test_run_is_resumable_and_manifest_locked(self) -> None:
        class FakeGenerator:
            backend_name = "our"
            model = "test-model"
            runtime_metadata = {"adapter": "FakeGenerator"}

            def __init__(self) -> None:
                self.calls = 0

            def generate(self, task: SpiderTask, *, spider_root: str | Path) -> tuple[str, dict[str, int]]:
                self.calls += 1
                return "SELECT 1;", {"input_tokens": 3, "output_tokens": 1}

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            data = root / "tasks.jsonl"
            data.write_text(
                json.dumps({"instance_id": "local001", "db": "demo", "question": "Q", "external_knowledge": ""}) + "\n",
                encoding="utf-8",
            )
            manifest = create_manifest(load_tasks(data), count=1, seed=7, dataset_path=data)
            manifest_path = root / "manifest.json"
            write_manifest(manifest, manifest_path)
            self.assertEqual(["local001"], load_manifest_task_ids(manifest_path, data_path=data))
            generator = FakeGenerator()
            output = root / "records.jsonl"
            first = run_tasks(
                data_path=data,
                spider_root=root,
                task_ids=["local001"],
                generator=generator,
                output_path=output,
                sql_directory=root / "sql",
                run_id="run-1",
            )
            second = run_tasks(
                data_path=data,
                spider_root=root,
                task_ids=["local001"],
                generator=generator,
                output_path=output,
                sql_directory=root / "sql",
                run_id="run-1",
                resume=True,
            )
            self.assertEqual(1, generator.calls)
            self.assertEqual("SELECT 1;", (root / "sql" / "local001.sql").read_text(encoding="utf-8").strip())
            self.assertEqual(first[0].to_dict(), second[0].to_dict())

    def test_local_execution_writes_scorer_ready_csv_and_resumes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sqlite_root = root / "resource" / "databases" / "spider2-localdb"
            sqlite_root.mkdir(parents=True)
            connection = sqlite3.connect(sqlite_root / "demo.sqlite")
            try:
                connection.execute("CREATE TABLE measurements (value INTEGER)")
                connection.execute("INSERT INTO measurements VALUES (7)")
                connection.commit()
            finally:
                connection.close()
            data = root / "tasks.jsonl"
            data.write_text(
                json.dumps({"instance_id": "local001", "db": "demo", "question": "Q", "external_knowledge": ""}) + "\n",
                encoding="utf-8",
            )
            sql_root = root / "sql"
            sql_root.mkdir()
            (sql_root / "local001.sql").write_text("SELECT value FROM measurements;\n", encoding="utf-8")
            output = root / "execution.jsonl"
            first = execute_tasks(
                data_path=data,
                spider_root=root,
                task_ids=["local001"],
                sql_directory=sql_root,
                csv_directory=root / "csv",
                output_path=output,
            )
            second = execute_tasks(
                data_path=data,
                spider_root=root,
                task_ids=["local001"],
                sql_directory=sql_root,
                csv_directory=root / "csv",
                output_path=output,
                resume=True,
            )
            self.assertEqual(1, len(first))
            self.assertEqual([], second)
            self.assertIsNone(first[0].error_class)
            self.assertEqual("value\n7", (root / "csv" / "local001.csv").read_text(encoding="utf-8").strip())

    def test_replicate_summary_keeps_official_scores_separate_from_raw_attempts(self) -> None:
        from tableflow_bench.extraction.spider2.runner import SpiderRunRecord

        first = SpiderRunRecord(
            backend="our", model="test-model", run_id="replicate-01", task_id="local001",
            database="demo", dialect="sqlite", elapsed_seconds=2.0, error_class="infra_failure",
        )
        second = SpiderRunRecord(
            backend="our", model="test-model", run_id="replicate-01", task_id="local001",
            database="demo", dialect="sqlite", elapsed_seconds=3.0, input_tokens=10, output_tokens=2,
        )
        scores = {
            ("our", "test-model", "replicate-01"): {
                "score_on_full_547": 1.0,
                "score_on_covered_tasks": 1.0,
            }
        }
        summary = summarize_replicates(
            [first, second], official_scores=scores, expected_replicates=1, expected_task_count=1,
            input_price=2.0, output_price=10.0,
        )
        row = summary["our:test-model"]
        self.assertEqual(1, summary["_run_audit"]["retried_attempt_count"])
        self.assertEqual(1, row["complete_scored_run_count"])
        self.assertEqual(1.0, row["metrics"]["full_547_score"]["mean"])


if __name__ == "__main__":
    unittest.main()
