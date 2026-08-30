from __future__ import annotations

import unittest
import tempfile
from pathlib import Path

from tableflow.processing.runtime.evidence_policy import (
    EvidenceClaim,
    EvidenceDisposition,
    EvidencePhase,
    EvidenceSource,
    annotate_issue,
    decide_disposition,
)
from tableflow.processing.runtime.plan_guard import review_plan_conformance
from tableflow.processing.runtime.pre_final_lesson_guard import review_pre_final_lesson_guard
from tableflow.processing.runtime.standalone_runner import _pre_execution_script_guard


class SDKEvidencePolicyTests(unittest.TestCase):
    def test_heuristic_language_guess_cannot_block_execution(self) -> None:
        claim = EvidenceClaim(
            code="guessed_pivot_missing",
            source=EvidenceSource.HEURISTIC_HYPOTHESIS,
            phase=EvidencePhase.PRE_EXECUTION,
            failed=True,
        )
        self.assertEqual(decide_disposition(claim), EvidenceDisposition.SHADOW)
        self.assertFalse(claim.is_hard_failure)

    def test_model_graph_mismatch_requests_repair_not_veto(self) -> None:
        claim = EvidenceClaim(
            code="operation_graph_coverage_gap",
            source=EvidenceSource.MODEL_GROUNDED_PROPOSAL,
            phase=EvidencePhase.PRE_EXECUTION,
            failed=True,
        )
        self.assertEqual(decide_disposition(claim), EvidenceDisposition.REPAIR)

    def test_direct_safety_and_execution_facts_can_block(self) -> None:
        for source in (EvidenceSource.SYSTEM_SAFETY, EvidenceSource.EXECUTION_FACT):
            with self.subTest(source=source):
                claim = EvidenceClaim(
                    code="unsafe_or_failed",
                    source=source,
                    phase=EvidencePhase.PRE_EXECUTION,
                    failed=True,
                    directly_observed=True,
                    safety_impact=source is EvidenceSource.SYSTEM_SAFETY,
                )
                self.assertEqual(decide_disposition(claim), EvidenceDisposition.HARD_BLOCK)

    def test_explicit_constraint_blocks_only_after_observed_candidate_mismatch(self) -> None:
        pre_execution = EvidenceClaim(
            code="target_not_visible_in_script",
            source=EvidenceSource.EXPLICIT_PUBLIC_TEXT,
            phase=EvidencePhase.PRE_EXECUTION,
            failed=True,
            binds_explicit_constraint=True,
        )
        selected_artifact = EvidenceClaim(
            code="target_not_written",
            source=EvidenceSource.EXPLICIT_PUBLIC_TEXT,
            phase=EvidencePhase.CANDIDATE_SELECTION,
            failed=True,
            directly_observed=True,
            binds_explicit_constraint=True,
        )
        self.assertEqual(decide_disposition(pre_execution), EvidenceDisposition.REPAIR)
        self.assertEqual(decide_disposition(selected_artifact), EvidenceDisposition.HARD_BLOCK)

    def test_issue_annotation_overrides_local_blocking_label(self) -> None:
        annotated = annotate_issue(
            {"code": "regex_says_append", "severity": "blocking"},
            EvidenceClaim(
                code="regex_says_append",
                source=EvidenceSource.HEURISTIC_HYPOTHESIS,
                phase=EvidencePhase.PRE_EXECUTION,
                failed=True,
            ),
        )
        self.assertEqual(annotated["severity"], "shadow")
        self.assertEqual(annotated["runtime_disposition"], "shadow")

    def test_deterministic_ir_semantic_mismatch_does_not_block_safe_execution(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            script = Path(temporary) / "solution.py"
            script.write_text(
                "import pandas as pd\n"
                "df = pd.DataFrame({'score': [1]})\n"
                "df['quality'] = 'ok'\n",
                encoding="utf-8",
            )
            report = review_plan_conformance(
                script_path=script,
                operation_plan=[],
                operation_plan_source="missing_model_graph",
                tabular_ir={
                    "modality": "csv",
                    "nodes": [{"node_id": "rule_1", "primary_operation": "append"}],
                },
                optimizer_plan={},
            )
        self.assertTrue(report["valid"])
        self.assertEqual(report["issues"], [])
        self.assertIn(
            "script_missing_critical_ir_operator",
            {item["code"] for item in report["shadow_diagnostics"]},
        )

    def test_grounded_graph_static_absence_remains_shadow_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            script = Path(temporary) / "solution.py"
            script.write_text("result = 1\n", encoding="utf-8")
            report = review_plan_conformance(
                script_path=script,
                operation_plan=[{"node_id": "n1", "operation": "pivot"}],
                operation_plan_source="model_grounded_operation_graph",
                tabular_ir={
                    "modality": "csv",
                    "nodes": [{"node_id": "n1", "primary_operation": "pivot"}],
                },
                optimizer_plan={},
            )
        self.assertTrue(report["valid"])
        self.assertEqual(report["repair_issues"], [])
        self.assertIn(
            "model_graph_action_not_lowered",
            {item["code"] for item in report["shadow_diagnostics"]},
        )
        self.assertIn(
            "script_missing_critical_ir_operator",
            {item["code"] for item in report["shadow_diagnostics"]},
        )

    def test_openpyxl_load_workbook_satisfies_grounded_load_action(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            script = Path(temporary) / "solution.py"
            script.write_text(
                "from openpyxl import load_workbook\n"
                "book = load_workbook('input.xlsx')\n"
                "book.save('output.xlsx')\n",
                encoding="utf-8",
            )
            report = review_plan_conformance(
                script_path=script,
                operation_plan=[
                    {"node_id": "load", "operation": "load"},
                    {"node_id": "save", "operation": "write"},
                ],
                operation_plan_source="model_grounded_operation_graph",
                tabular_ir={"modality": "workbook", "nodes": []},
                optimizer_plan={},
            )
        self.assertEqual(report["repair_issues"], [])
        self.assertNotIn(
            "model_graph_action_not_lowered",
            {item["code"] for item in report["shadow_diagnostics"]},
        )

    def test_syntax_error_remains_a_hard_pre_execution_fact(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            script = Path(temporary) / "solution.py"
            script.write_text("if True print('broken')\n", encoding="utf-8")
            report = review_plan_conformance(
                script_path=script,
                operation_plan=[],
                tabular_ir={"modality": "csv", "nodes": []},
                optimizer_plan={},
            )
        self.assertFalse(report["valid"])
        self.assertEqual(
            [item["code"] for item in report["issues"]],
            ["optimizer_script_syntax_error"],
        )

    def test_plan_like_language_is_shadow_until_execution_proves_failure(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            script = Path(temporary) / "solution.py"
            script.write_text("print('I will inspect the workbook')\n", encoding="utf-8")
            report = _pre_execution_script_guard(script)
        self.assertTrue(report["valid"])
        self.assertEqual(report["issues"], [])
        self.assertEqual(
            [item["code"] for item in report["shadow_diagnostics"]],
            ["future_intent_solution_script"],
        )

    def test_selected_regex_lesson_remains_shadow_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            script = Path(temporary) / "solution.py"
            script.write_text(
                "import pandas as pd\n"
                "result = left.merge(right, on='id', how='inner')\n",
                encoding="utf-8",
            )
            report = review_pre_final_lesson_guard(
                script_path=script,
                task_objective="Retain all rows from input1 and merge input2 on id.",
                raw_paths=[],
                experience_replay_summary={
                    "selected_lesson_ids": ["csv_left_retention_join_policy"]
                },
            )
        self.assertTrue(report["valid"])
        self.assertEqual(report["issues"], [])
        self.assertEqual(report["legacy_detected_issue_count"], 1)
        self.assertEqual(report["shadow_diagnostics"][0]["severity"], "shadow")


if __name__ == "__main__":
    unittest.main()
