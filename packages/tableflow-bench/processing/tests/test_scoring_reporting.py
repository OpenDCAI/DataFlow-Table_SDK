from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from tableflow_bench.processing.reporting import _overall_accuracy, build_report
from tableflow_bench.processing.scoring import (
    _assert_generation_ready_for_scoring,
    _manifest_task_uids,
    _summarize,
)


class ScoringReportingTests(unittest.TestCase):
    def test_scoring_gate_retries_provider_interruptions_but_keeps_agent_failures(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            backend_root = Path(temporary) / "our"
            backend_root.mkdir()
            records_path = backend_root / "records.jsonl"
            interrupted = {
                "task_uid": "Template/06_05",
                "status": "agent_failure",
                "attempt": 1,
                "error": "Provider halted: quota_exhausted",
            }
            records_path.write_text(json.dumps(interrupted) + "\n", encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "interrupted=1"):
                _assert_generation_ready_for_scoring(
                    backend_root,
                    {"Template/06_05"},
                )

            valid_agent_failure = {
                **interrupted,
                "error": "Agent produced no readable workbook",
            }
            records_path.write_text(
                json.dumps(valid_agent_failure) + "\n",
                encoding="utf-8",
            )
            _assert_generation_ready_for_scoring(
                backend_root,
                {"Template/06_05"},
            )

    def test_summary_matches_official_missing_output_denominators(self) -> None:
        summary = _summarize(
            [
                {
                    "accuracy": 1.0,
                    "regression_accuracy": 0.8,
                    "modification_accuracy": 0.6,
                    "error_message": "",
                },
                {
                    "accuracy": 0.0,
                    "regression_accuracy": 0.0,
                    "modification_accuracy": 0.0,
                    "error_message": "processed workbook does not exist",
                },
            ],
            missing=1,
        )
        self.assertEqual(summary["accuracy"], 0.5)
        self.assertEqual(summary["modification"], 0.3)
        self.assertEqual(summary["regression_accuracy"], 0.8)
        self.assertEqual(summary["modification_accuracy"], 0.6)

    def test_sample_scope_comes_from_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "manifest.json"
            path.write_text(
                json.dumps({"task_uids": ["Debugging/01_09", "Template/06_05"]}),
                encoding="utf-8",
            )
            self.assertEqual(
                _manifest_task_uids(path),
                {"Debugging/01_09", "Template/06_05"},
            )

    def test_overall_accuracy_uses_paper_task_weighting(self) -> None:
        self.assertEqual(
            _overall_accuracy(
                {"accuracy": 0.5, "task_count": 297},
                {"all_task_avg_score": 0.75},
                24,
            ),
            "51.87%",
        )

    def test_report_is_factual_and_uses_manifest_model(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "run"
            backend = root / "our"
            backend.mkdir(parents=True)
            manifest = {
                "model": "claude-sonnet-5",
                "model_call_limit": 50,
                "prompt_contract": "spreadsheetbench2.official-instance-template.v1",
                "task_count": 1,
            }
            (backend / "manifest.json").write_text(
                json.dumps(manifest),
                encoding="utf-8",
            )
            record = {
                "task_uid": "Template/06_05",
                "status": "completed",
                "duration_sec": 12.5,
                "usage": {
                    "input_tokens": 100,
                    "output_tokens": 20,
                    "reported_cost_usd": 999.0,
                },
            }
            (backend / "records.jsonl").write_text(
                json.dumps(record) + "\n",
                encoding="utf-8",
            )
            score_dir = backend / "scores"
            score_dir.mkdir()
            score = {
                "overall_non_visual": {
                    "accuracy": 1.0,
                    "correct_tasks": 1,
                    "task_count": 1,
                    "regression_accuracy": 1.0,
                    "modification": 1.0,
                    "modification_accuracy": 1.0,
                },
                "categories": {
                    "Template": {
                        "accuracy": 1.0,
                        "correct_tasks": 1,
                        "task_count": 1,
                        "modification": 1.0,
                    }
                },
            }
            (score_dir / "official_non_visual.json").write_text(
                json.dumps(score),
                encoding="utf-8",
            )
            output = root / "report.md"
            text = build_report(run_root=root, output_path=output)
            self.assertIn("claude-sonnet-5", text)
            self.assertIn("100.00% (1/1)", text)
            self.assertIn("公开业务 instruction", text)
            self.assertNotIn("三个 Agent 收到完全相同", text)
            self.assertNotIn("gpt-oss", text)
            self.assertNotIn("当前网关未提供", text)

            priced_output = root / "priced-report.md"
            priced = build_report(
                run_root=root,
                output_path=priced_output,
                input_rate=1.0,
                output_rate=2.0,
                cache_read_rate=0.0,
                cache_write_rate=0.0,
            )
            self.assertIn("0.000140", priced)
            self.assertNotIn("999.000000", priced)


if __name__ == "__main__":
    unittest.main()
