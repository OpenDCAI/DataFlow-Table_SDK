"""Offline tests for Spider 2.0-Lite preparation safeguards."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from tableflow_bench.extraction.spider2.models import SpiderTask, dialect_for_instance
from tableflow_bench.extraction.spider2.preflight import run_preflight
from tableflow_bench.extraction.spider2.sampling import create_manifest, load_tasks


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

    def test_preflight_normalizes_public_resource_directory_name(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "spider2-lite"
            (root / "resource" / "databases" / "sqlite" / "DB_IMDB").mkdir(parents=True)
            (root / "resource" / "databases" / "sqlite" / "DB_IMDB" / "DDL.csv").write_text("table_name,ddl\n")
            (root / "resource" / "documents").mkdir(parents=True)
            (root / "evaluation_suite").mkdir(parents=True)
            (root / "evaluation_suite" / "evaluate.py").write_text("# sqlite only\n")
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


if __name__ == "__main__":
    unittest.main()
