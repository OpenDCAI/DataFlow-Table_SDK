from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace

from tableflow_bench.processing.reporting import _overall_accuracy, build_report
from tableflow_bench.processing.scoring import (
    _assert_generation_ready_for_scoring,
    _manifest_task_uids,
    _refresh_with_isolated_benchmark_excel,
    _summarize,
    prepare_scoring_outputs_with_excel,
    refresh_with_excel,
    _open_private_scoring_excel,
)


class ScoringReportingTests(unittest.TestCase):
    def test_private_scoring_delegates_to_verified_runtime_and_records_ownership(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            app = object()
            calls = []
            def open_owned(client, executable, *, owned_pid_file):
                calls.append((client, executable))
                owned_pid_file.write_text(json.dumps({'pids': [456]}))
                return app, 'verified_private_com_dispatch'
            runtime = SimpleNamespace(_open_excel_application=open_owned)
            client = object()
            with patch('tableflow_bench.processing.scoring._load_verified_excel_runtime', return_value=runtime):
                actual = _open_private_scoring_excel(client, root / 'EXCEL.EXE',
                                                     owned_pid_file=root / 'private' / 'pid.json')
            self.assertEqual(actual, (app, [456], 'verified_private_com_dispatch'))
            self.assertEqual(len(calls), 1)
            self.assertIs(calls[0][0], client)

    def test_required_excel_failure_cannot_silently_switch_official_backend(self):
        from tableflow_bench.processing.sheetcopilot_scoring import _ComparatorContext, SheetCopilotRunError
        with tempfile.TemporaryDirectory() as temporary:
            context = _ComparatorContext(Path(temporary), None, True)
            with (
                patch.dict('os.environ', {'TABLEFLOW_SCORER_REQUIRE_EXCEL': '1'}),
                patch('tableflow_bench.processing.sheetcopilot_scoring.os.name', 'nt'),
                patch.object(context, '_enter_windows', side_effect=RuntimeError('unverified WPS')),
                patch.object(context, '_enter_ubuntu') as fallback,
            ):
                with self.assertRaisesRegex(SheetCopilotRunError, 'Required Microsoft Excel'):
                    context.__enter__()
                self.assertEqual(fallback.call_count, 0)

    def test_formula_refresh_prefers_the_isolated_benchmark_excel_worker(self) -> None:
        expected = {
            "ok": True,
            "processed": 1,
            "failures": [],
            "startup_method": "isolated_benchmark_excel_worker",
        }
        with (
            patch(
                "tableflow_bench.processing.scoring._refresh_with_isolated_benchmark_excel",
                return_value=expected,
            ) as isolated,
            patch(
                "tableflow_bench.processing.scoring._refresh_with_excel_in_process"
            ) as fallback,
        ):
            actual = refresh_with_excel([Path("candidate.xlsx")])
        self.assertEqual(actual, expected)
        isolated.assert_called_once()
        fallback.assert_not_called()

    def test_formula_refresh_uses_a_copy_and_keeps_raw_artifact_immutable(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            raw = root / "our" / "outputs" / "Template" / "01_01_output.xlsx"
            raw.parent.mkdir(parents=True)
            raw.write_bytes(b"raw-generation-artifact")
            derived_root = root / "our" / "scores" / "scoring_inputs" / "outputs"

            def fake_refresh(paths: list[Path]) -> dict[str, object]:
                self.assertEqual(len(paths), 1)
                paths[0].write_bytes(b"recalculated-scoring-copy")
                return {"ok": True, "processed": 1, "failures": []}

            with patch(
                "tableflow_bench.processing.scoring.refresh_with_excel",
                side_effect=fake_refresh,
            ):
                report = prepare_scoring_outputs_with_excel(
                    source_output_root=root / "our" / "outputs",
                    derived_output_root=derived_root,
                )

            self.assertEqual(raw.read_bytes(), b"raw-generation-artifact")
            self.assertEqual(
                (derived_root / "Template" / "01_01_output.xlsx").read_bytes(),
                b"recalculated-scoring-copy",
            )
            self.assertTrue(report["raw_artifacts_unchanged"])

    def test_isolated_excel_refresh_uses_the_owned_single_calculation_worker(self) -> None:
        # The entry point delegates to the shared worker, rather than launch a
        # second implementation. Real Excel coverage is checked by verify_excel.
        from unittest.mock import Mock
        from openpyxl import Workbook
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            workbook = root / "candidate.xlsx"
            book = Workbook()
            book.active["A1"] = 1
            book.save(workbook)
            book.close()
            runtime = SimpleNamespace(
                find_microsoft_excel=lambda *args: root / "EXCEL.EXE",
                recalculate_workbook_copies=Mock(return_value={
                    "status": "available", "cleanup": {"confirmed": True},
                    "items": [{"file": workbook.name, "ok": True}],
                }),
            )
            with patch("tableflow_bench.processing.scoring._load_verified_excel_runtime", return_value=runtime):
                report = _refresh_with_isolated_benchmark_excel([workbook])
            self.assertTrue(report["ok"])
            self.assertEqual(report["processed"], 1)
            self.assertEqual(runtime.recalculate_workbook_copies.call_count, 1)
            self.assertEqual(runtime.recalculate_workbook_copies.call_args.kwargs["calculation_method"], "automatic")
            self.assertIn("derived_sha256", report["items"][0])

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
