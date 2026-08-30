from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from copy import copy
from pathlib import Path
from unittest.mock import patch

from openpyxl import Workbook, load_workbook

from tableflow.processing.sandbox.python_runner import run_solution_script
from tableflow.processing.agents.orchestrator import (
    SDKProcessingArtifacts,
    _candidate_probe_root,
    _confirm_probed_final_script,
    _scope_review_surfaced_after_declaration_repair,
)
from tableflow.processing.runtime.candidate_probe import (
    CandidateProbeSession,
    _reconcile_write_scope,
)
from tableflow.processing.runtime.models import SDKProcessingPayload
from tableflow.processing.runtime.operation_graph import OperationGraphSession


def _workbook_write_script(cell: str, value: object) -> str:
    return (
        "import argparse\n"
        "from pathlib import Path\n"
        "from openpyxl import load_workbook\n"
        "parser = argparse.ArgumentParser()\n"
        "parser.add_argument('--input', required=True)\n"
        "parser.add_argument('--output_path_dir', required=True)\n"
        "args = parser.parse_args()\n"
        "book = load_workbook(Path(args.input) / 'input.xlsx', data_only=False)\n"
        f"book.active[{cell!r}] = {value!r}\n"
        "book.save(Path(args.output_path_dir) / 'candidate.xlsx')\n"
        "book.close()\n"
    )


def _write_contract(cell: str, mode: str) -> dict[str, object]:
    return {
        "write_targets": [
            {
                "sheet": "Sheet",
                "range": cell,
                "reason": "exact inspected target",
                "status": "explicit",
                "change_mode": mode,
            }
        ]
    }


class SDKPythonSandboxTests(unittest.TestCase):
    def test_scope_review_closure_requires_an_originating_preserve_conflict(self) -> None:
        previous = {
            "reason": "exact_final_script_needs_write_scope_reconciliation",
        }
        current = {
            "reason": "exact_final_script_pending_scope_divergence_review",
            "artifact_usable": True,
            "matched_candidate_id": "candidate_1",
        }

        self.assertTrue(
            _scope_review_surfaced_after_declaration_repair(
                previous,
                current,
                ["declared_preserve_violation:input.xlsx:Sheet:A1"],
            )
        )
        self.assertFalse(
            _scope_review_surfaced_after_declaration_repair(
                previous,
                current,
                ["change_outside_combined_write_envelope:input.xlsx:Sheet:A1"],
            )
        )

    def test_candidate_probe_root_stays_below_windows_deep_path_failure(self) -> None:
        workspace = Path("C:/") / ("nested" * 30) / "workspace"
        short = _candidate_probe_root(workspace, session_id="a" * 32)
        historical = (
            workspace.parent
            / "interactive_candidate_probes"
            / f"session_{'a' * 32}"
            / "probe_1"
            / "sandbox_tmp"
        )

        self.assertGreater(len(str(historical)), 260)
        self.assertLess(len(str(short / "p1" / "sandbox_tmp")), 260)
        self.assertEqual(short.parts[-2:], (".p", "aaaaaaaa"))

    def test_candidate_probe_executes_from_a_real_deep_windows_workspace(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            deep = Path(temporary)
            index = 0
            while len(str(deep / "workspace")) < 190:
                deep = deep / f"s{index:02d}_{'x' * 20}"
                index += 1
            input_dir = deep / "workspace"
            input_dir.mkdir(parents=True)
            (input_dir / "input.csv").write_text("value\n1\n", encoding="utf-8")
            probe_root = _candidate_probe_root(input_dir, session_id="b" * 32)
            historical = (
                input_dir.parent
                / "interactive_candidate_probes"
                / f"session_{'b' * 32}"
                / "probe_1"
                / "sandbox_tmp"
            )
            script = (
                "import argparse\n"
                "from pathlib import Path\n"
                "parser = argparse.ArgumentParser()\n"
                "parser.add_argument('--input', required=True)\n"
                "parser.add_argument('--output_path_dir', required=True)\n"
                "args = parser.parse_args()\n"
                "source = Path(args.input) / 'input.csv'\n"
                "target = Path(args.output_path_dir) / 'result.csv'\n"
                "target.write_bytes(source.read_bytes())\n"
            )

            observation = CandidateProbeSession(
                workspace_root=input_dir,
                probe_root=probe_root,
                max_executions=1,
                timeout_sec=30,
            ).execute(script)

            self.assertGreater(len(str(historical)), 260)
            self.assertLess(len(str(probe_root / "p1" / "sandbox_tmp")), 260)
            self.assertTrue(observation["execution"]["ok"], observation)
            self.assertEqual(observation["artifacts"][0]["kind"], "csv")

    def test_candidate_probe_returns_facts_and_enforces_one_execution_budget(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            input_dir = root / "workspace"
            input_dir.mkdir()
            workbook = Workbook()
            workbook.active["A1"] = 5
            workbook.save(input_dir / "input.xlsx")
            workbook.close()
            script = (
                "import argparse\n"
                "from pathlib import Path\n"
                "from openpyxl import load_workbook\n"
                "parser = argparse.ArgumentParser()\n"
                "parser.add_argument('--input', required=True)\n"
                "parser.add_argument('--output_path_dir', required=True)\n"
                "args = parser.parse_args()\n"
                "book = load_workbook(Path(args.input) / 'input.xlsx', data_only=False)\n"
                "book.active['B1'] = '=#REF!'\n"
                "book.save(Path(args.output_path_dir) / 'candidate.xlsx')\n"
                "book.close()\n"
            )
            session = CandidateProbeSession(
                workspace_root=input_dir,
                probe_root=root / "probes" / "session",
                max_executions=1,
                timeout_sec=30,
            )

            diagnostic = session.execute(
                "import argparse\n"
                "parser = argparse.ArgumentParser()\n"
                "parser.add_argument('--input', required=True)\n"
                "parser.add_argument('--output_path_dir', required=True)\n"
                "args = parser.parse_args()\n"
                "print(args.input)\n"
            )
            observation = session.execute(script)
            exhausted = session.execute(script)

            self.assertEqual(
                diagnostic["reason"],
                "candidate_probe_requires_artifact_writer",
            )
            self.assertFalse(diagnostic["execution_budget_consumed"])
            self.assertTrue(observation["execution"]["ok"], observation)
            self.assertEqual(observation["artifacts"][0]["kind"], "workbook")
            self.assertEqual(
                observation["artifacts"][0]["formula_error_cells"],
                ["Sheet!B1"],
            )
            self.assertFalse(observation["execution_verified"])
            self.assertEqual(exhausted["reason"], "candidate_probe_budget_exhausted")
            original = load_workbook(input_dir / "input.xlsx", data_only=False)
            try:
                self.assertIsNone(original.active["B1"].value)
            finally:
                original.close()

    def test_candidate_probe_distinguishes_preexisting_and_new_formula_errors(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            input_dir = root / "workspace"
            input_dir.mkdir()
            workbook = Workbook()
            workbook.active["A1"] = "=#REF!"
            workbook.active["B1"] = 1
            workbook.save(input_dir / "input.xlsx")
            workbook.close()

            def candidate(cell: str, value: str) -> str:
                return (
                    "import argparse\n"
                    "from pathlib import Path\n"
                    "from openpyxl import load_workbook\n"
                    "parser = argparse.ArgumentParser()\n"
                    "parser.add_argument('--input', required=True)\n"
                    "parser.add_argument('--output_path_dir', required=True)\n"
                    "args = parser.parse_args()\n"
                    "book = load_workbook(Path(args.input) / 'input.xlsx', data_only=False)\n"
                    f"book.active[{cell!r}] = {value!r}\n"
                    "book.save(Path(args.output_path_dir) / 'candidate.xlsx')\n"
                    "book.close()\n"
                )

            unchanged_error = CandidateProbeSession(
                workspace_root=input_dir,
                probe_root=root / "probes" / "preexisting",
                max_executions=1,
                timeout_sec=30,
            ).execute(candidate("B1", "updated"))
            new_error = CandidateProbeSession(
                workspace_root=input_dir,
                probe_root=root / "probes" / "new",
                max_executions=1,
                timeout_sec=30,
            ).execute(candidate("C1", "=#DIV/0!"))
            changed_error = CandidateProbeSession(
                workspace_root=input_dir,
                probe_root=root / "probes" / "changed",
                max_executions=1,
                timeout_sec=30,
            ).execute(candidate("A1", "=#DIV/0!"))

            first_artifact = unchanged_error["artifacts"][0]
            self.assertEqual(unchanged_error["candidate_id"], "candidate_1")
            self.assertEqual(
                first_artifact["preexisting_formula_error_cells"],
                ["Sheet!A1"],
            )
            self.assertEqual(first_artifact["new_formula_error_cells"], [])
            self.assertTrue(unchanged_error["execution_verified"], unchanged_error)

            second_artifact = new_error["artifacts"][0]
            self.assertEqual(
                second_artifact["preexisting_formula_error_cells"],
                ["Sheet!A1"],
            )
            self.assertEqual(
                second_artifact["new_formula_error_cells"],
                ["Sheet!C1"],
            )
            self.assertFalse(new_error["execution_verified"])

            changed_artifact = changed_error["artifacts"][0]
            self.assertEqual(changed_artifact["preexisting_formula_error_cells"], [])
            self.assertEqual(
                changed_artifact["new_formula_error_cells"],
                ["Sheet!A1"],
            )
            self.assertFalse(changed_error["execution_verified"])

    def test_preexisting_formula_error_blocks_only_after_model_adopts_it(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            input_dir = root / "workspace"
            input_dir.mkdir()
            workbook = Workbook()
            workbook.active["A1"] = "=#REF!"
            workbook.active["B1"] = 1
            workbook.save(input_dir / "input.xlsx")
            workbook.close()
            script = _workbook_write_script("B1", 2)

            unclaimed = CandidateProbeSession(
                workspace_root=input_dir,
                probe_root=root / "probes" / "unclaimed",
                max_executions=1,
                timeout_sec=30,
            ).execute(script)
            adopted_session = CandidateProbeSession(
                workspace_root=input_dir,
                probe_root=root / "probes" / "adopted",
                max_executions=1,
                timeout_sec=30,
            )
            adopted_session.configure_task_contract(
                {
                    **_write_contract("B1", "replace"),
                    "formula_error_targets": [
                        {
                            "sheet": "Sheet",
                            "range": "A1",
                            "reason": "the inspected source defect is part of this repair",
                        }
                    ],
                }
            )
            adopted = adopted_session.execute(script)

        self.assertTrue(unclaimed["execution_verified"], unclaimed)
        self.assertFalse(adopted["execution_verified"], adopted)
        self.assertEqual(
            adopted["formula_error_obligations"]["unresolved_cells"],
            ["Sheet!A1"],
        )
        self.assertIn(
            "declared_formula_error_unresolved:Sheet!A1",
            adopted["factual_blockers"],
        )

    def test_adopted_formula_error_obligation_clears_when_resolved(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            input_dir = root / "workspace"
            input_dir.mkdir()
            workbook = Workbook()
            workbook.active["A1"] = "=#REF!"
            workbook.save(input_dir / "input.xlsx")
            workbook.close()
            session = CandidateProbeSession(
                workspace_root=input_dir,
                probe_root=root / "probes" / "session",
                max_executions=1,
                timeout_sec=30,
            )
            session.configure_task_contract(
                {
                    **_write_contract("A1", "replace"),
                    "formula_error_targets": [
                        {
                            "sheet": "Sheet",
                            "range": "A1",
                            "reason": "the inspected source defect is part of this repair",
                        }
                    ],
                }
            )
            observation = session.execute(_workbook_write_script("A1", "=1"))

        self.assertTrue(observation["execution_verified"], observation)
        self.assertEqual(
            observation["formula_error_obligations"]["resolved_cells"],
            ["Sheet!A1"],
        )
        self.assertEqual(
            observation["formula_error_obligations"]["unresolved_cells"],
            [],
        )

    def test_candidate_probe_repairs_proven_direct_arithmetic_text_reference(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            input_dir = root / "workspace"
            input_dir.mkdir()
            workbook = Workbook()
            sheet = workbook.active
            sheet["B1"] = "Revenue label"
            sheet["C1"] = 100
            sheet["C2"] = 40
            workbook.save(input_dir / "input.xlsx")
            workbook.close()

            def candidate(formula: str) -> str:
                return (
                    "import argparse\n"
                    "from pathlib import Path\n"
                    "from openpyxl import load_workbook\n"
                    "parser = argparse.ArgumentParser()\n"
                    "parser.add_argument('--input', required=True)\n"
                    "parser.add_argument('--output_path_dir', required=True)\n"
                    "args = parser.parse_args()\n"
                    "book = load_workbook(Path(args.input) / 'input.xlsx', data_only=False)\n"
                    f"book.active['D1'] = {formula!r}\n"
                    "book.save(Path(args.output_path_dir) / 'candidate.xlsx')\n"
                    "book.close()\n"
                )

            first_script = candidate("=C1-B1")
            fixed_script = candidate("=C1-C2")
            session = CandidateProbeSession(
                workspace_root=input_dir,
                probe_root=root / "probes" / "session",
                max_executions=2,
                timeout_sec=30,
            )

            first = session.execute(first_script)
            second = session.execute(
                fixed_script,
                base_candidate_id=first["candidate_id"],
                revision_reason=(
                    "D1 directly subtracts the observed text cell B1; use the numeric C2 operand."
                ),
            )
            best_candidate_id = session.best_available_candidate()[0]

        issues = first["artifacts"][0]["workbook_diff"]["proven_formula_issues"]
        self.assertEqual(len(issues), 1)
        self.assertEqual(
            issues[0]["code"],
            "direct_arithmetic_references_nonnumeric_text",
        )
        self.assertEqual(issues[0]["cell"], "Sheet!D1")
        self.assertTrue(first["artifact_usable"])
        self.assertFalse(first["execution_verified"])
        self.assertTrue(first["revision_allowed"])
        self.assertEqual(first["allowed_revision_cells"], ["Sheet!D1"])
        self.assertIn(
            "proven_formula_issue:Sheet!D1:direct_arithmetic_references_nonnumeric_text",
            first["factual_blockers"],
        )
        self.assertTrue(second["execution_verified"], second)
        self.assertEqual(
            best_candidate_id,
            second["candidate_id"],
        )
        self.assertTrue(second["revision_scope_conformance"], second)

    def test_candidate_probe_rejects_repair_that_overwrites_formula_operand(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            input_dir = root / "workspace"
            input_dir.mkdir()
            workbook = Workbook()
            sheet = workbook.active
            sheet["B1"] = "Revenue label"
            sheet["C1"] = 100
            workbook.save(input_dir / "input.xlsx")
            workbook.close()

            def candidate(*, overwrite_label: bool) -> str:
                overwrite = "book.active['B1'] = 40\n" if overwrite_label else ""
                return (
                    "import argparse\n"
                    "from pathlib import Path\n"
                    "from openpyxl import load_workbook\n"
                    "parser = argparse.ArgumentParser()\n"
                    "parser.add_argument('--input', required=True)\n"
                    "parser.add_argument('--output_path_dir', required=True)\n"
                    "args = parser.parse_args()\n"
                    "book = load_workbook(Path(args.input) / 'input.xlsx', data_only=False)\n"
                    + overwrite
                    + "book.active['D1'] = '=C1-B1'\n"
                    "book.save(Path(args.output_path_dir) / 'candidate.xlsx')\n"
                    "book.close()\n"
                )

            session = CandidateProbeSession(
                workspace_root=input_dir,
                probe_root=root / "probes" / "session",
                max_executions=2,
                timeout_sec=30,
            )
            first = session.execute(candidate(overwrite_label=False))
            second = session.execute(
                candidate(overwrite_label=True),
                base_candidate_id=first["candidate_id"],
                revision_reason="Replace the observed text operand with a number.",
            )
            best_candidate_id = session.best_available_candidate()[0]

        self.assertEqual(first["allowed_revision_cells"], ["Sheet!D1"])
        self.assertFalse(second["accepted"])
        self.assertEqual(
            second["reason"],
            "revision_adds_static_writes_outside_allowed_cells",
        )
        self.assertEqual(
            second["static_scope"]["new_writes_outside_allowed_cells"],
            ["Sheet!B1"],
        )
        self.assertFalse(second["execution_budget_consumed"])
        self.assertEqual(best_candidate_id, first["candidate_id"])

    def test_formula_frontier_gets_one_cell_local_revision(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            input_dir = root / "workspace"
            input_dir.mkdir()
            workbook = Workbook()
            sheet = workbook.active
            sheet["B1"].number_format = "0.00"
            for column, formula in zip((2, 3, 4), ("=A1", "=B1", "=C1")):
                cell = sheet.cell(row=1, column=column, value=formula)
                cell._style = copy(sheet["B1"]._style)
            sheet["E1"]._style = copy(sheet["D1"]._style)
            sheet["E2"] = "downstream"
            workbook.save(input_dir / "input.xlsx")
            workbook.close()

            def candidate(*, fill_frontier: bool) -> str:
                fill = "book.active['E1'] = '=D1'\n" if fill_frontier else ""
                return (
                    "import argparse\n"
                    "from pathlib import Path\n"
                    "from openpyxl import load_workbook\n"
                    "parser = argparse.ArgumentParser()\n"
                    "parser.add_argument('--input', required=True)\n"
                    "parser.add_argument('--output_path_dir', required=True)\n"
                    "args = parser.parse_args()\n"
                    "book = load_workbook(Path(args.input) / 'input.xlsx', data_only=False)\n"
                    + fill
                    + "book.save(Path(args.output_path_dir) / 'candidate.xlsx')\n"
                    "book.close()\n"
                )

            session = CandidateProbeSession(
                workspace_root=input_dir,
                probe_root=root / "probes" / "session",
                max_executions=2,
                timeout_sec=30,
            )
            first = session.execute(candidate(fill_frontier=False))
            second = session.execute(
                candidate(fill_frontier=True),
                base_candidate_id=first["candidate_id"],
                revision_reason="Fill the repeated style-backed formula frontier at Sheet E1.",
            )

        self.assertEqual(first["allowed_revision_cells"], ["Sheet!E1"])
        self.assertFalse(first["execution_verified"])
        self.assertIn(
            "formula_frontier_confirmation_required:1",
            first["factual_blockers"],
        )
        self.assertTrue(second["revision_scope_conformance"], second)
        self.assertTrue(second["execution_verified"], second)

    def test_candidate_probe_requires_same_model_confirmation_for_destructive_change(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            input_dir = root / "workspace"
            input_dir.mkdir()
            workbook = Workbook()
            workbook.active["B1"] = "Revenue label"
            workbook.save(input_dir / "input.xlsx")
            workbook.close()
            script = (
                "import argparse\n"
                "from pathlib import Path\n"
                "from openpyxl import load_workbook\n"
                "parser = argparse.ArgumentParser()\n"
                "parser.add_argument('--input', required=True)\n"
                "parser.add_argument('--output_path_dir', required=True)\n"
                "args = parser.parse_args()\n"
                "book = load_workbook(Path(args.input) / 'input.xlsx', data_only=False)\n"
                "book.active['B1'] = 40\n"
                "book.save(Path(args.output_path_dir) / 'candidate.xlsx')\n"
                "book.close()\n"
            )
            session = CandidateProbeSession(
                workspace_root=input_dir,
                probe_root=root / "probes" / "session",
                max_executions=2,
                timeout_sec=30,
            )
            first = session.execute(script)
            first_was_verified = first["execution_verified"]
            first_blockers = list(first["factual_blockers"])
            remaining_before = session.remaining_executions
            confirmed = session.execute(
                script,
                base_candidate_id=first["candidate_id"],
                revision_reason=(
                    "The public task explicitly requires replacing Sheet B1 with the numeric value 40."
                ),
                confirm_preservation=True,
            )

        risks = first["artifacts"][0]["workbook_diff"]["preservation_risks"]
        self.assertEqual(risks[0]["code"], "existing_text_replaced_by_nontext")
        self.assertEqual(risks[0]["cell"], "Sheet!B1")
        self.assertFalse(first_was_verified)
        self.assertIn("preservation_confirmation_required:1", first_blockers)
        self.assertTrue(confirmed["confirmation_only"])
        self.assertTrue(confirmed["execution_verified"])
        self.assertEqual(session.remaining_executions, remaining_before)

    def test_preservation_confirmation_cannot_cover_a_different_script(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            input_dir = root / "workspace"
            input_dir.mkdir()
            workbook = Workbook()
            workbook.active["B1"] = "Revenue label"
            workbook.save(input_dir / "input.xlsx")
            workbook.close()

            def candidate(value: int) -> str:
                return (
                    "import argparse\n"
                    "from pathlib import Path\n"
                    "from openpyxl import load_workbook\n"
                    "parser = argparse.ArgumentParser()\n"
                    "parser.add_argument('--input', required=True)\n"
                    "parser.add_argument('--output_path_dir', required=True)\n"
                    "args = parser.parse_args()\n"
                    "book = load_workbook(Path(args.input) / 'input.xlsx', data_only=False)\n"
                    f"book.active['B1'] = {value}\n"
                    "book.save(Path(args.output_path_dir) / 'candidate.xlsx')\n"
                    "book.close()\n"
                )

            session = CandidateProbeSession(
                workspace_root=input_dir,
                probe_root=root / "probes" / "session",
                max_executions=2,
                timeout_sec=30,
            )
            first = session.execute(candidate(40))
            rejected = session.execute(
                candidate(41),
                base_candidate_id=first["candidate_id"],
                revision_reason=(
                    "The public task explicitly requires replacing Sheet B1 with the numeric value 41."
                ),
                confirm_preservation=True,
            )

        self.assertEqual(
            rejected["reason"],
            "preservation_confirmation_script_must_be_unchanged",
        )
        self.assertFalse(rejected["execution_budget_consumed"])

    def test_confirmation_reuses_substantive_typed_write_reason(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            input_dir = root / "workspace"
            input_dir.mkdir()
            workbook = Workbook()
            workbook.active["B1"] = "Revenue label"
            workbook.save(input_dir / "input.xlsx")
            workbook.close()
            script = (
                "import argparse\n"
                "from pathlib import Path\n"
                "from openpyxl import load_workbook\n"
                "parser = argparse.ArgumentParser()\n"
                "parser.add_argument('--input', required=True)\n"
                "parser.add_argument('--output_path_dir', required=True)\n"
                "args = parser.parse_args()\n"
                "book = load_workbook(Path(args.input) / 'input.xlsx', data_only=False)\n"
                "book.active['B1'] = 40\n"
                "book.save(Path(args.output_path_dir) / 'candidate.xlsx')\n"
                "book.close()\n"
            )
            session = CandidateProbeSession(
                workspace_root=input_dir,
                probe_root=root / "probes" / "session",
                max_executions=2,
                timeout_sec=30,
            )
            session.configure_task_contract(
                {
                    "write_targets": [
                        {
                            "sheet": "Sheet",
                            "range": "B1",
                            "change_mode": "replace",
                            "reason": (
                                "The public task requires replacing the label with the numeric revenue value."
                            ),
                        }
                    ]
                }
            )
            first = session.execute(script)
            confirmed = session.execute(
                script,
                base_candidate_id=first["candidate_id"],
                confirm_preservation=True,
            )

        self.assertTrue(confirmed["confirmation_only"])
        self.assertTrue(confirmed["execution_verified"])
        self.assertEqual(
            confirmed["preservation_confirmation"]["evidence_source"],
            "typed_write_target_reasons",
        )

    def test_confirmation_rejects_empty_or_vague_typed_write_reason(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            input_dir = root / "workspace"
            input_dir.mkdir()
            workbook = Workbook()
            workbook.active["B1"] = "Revenue label"
            workbook.save(input_dir / "input.xlsx")
            workbook.close()
            script = (
                "import argparse\n"
                "from pathlib import Path\n"
                "from openpyxl import load_workbook\n"
                "parser = argparse.ArgumentParser()\n"
                "parser.add_argument('--input', required=True)\n"
                "parser.add_argument('--output_path_dir', required=True)\n"
                "args = parser.parse_args()\n"
                "book = load_workbook(Path(args.input) / 'input.xlsx', data_only=False)\n"
                "book.active['B1'] = 40\n"
                "book.save(Path(args.output_path_dir) / 'candidate.xlsx')\n"
                "book.close()\n"
            )
            session = CandidateProbeSession(
                workspace_root=input_dir,
                probe_root=root / "probes" / "session",
                max_executions=2,
                timeout_sec=30,
            )
            session.configure_task_contract(
                {
                    "write_targets": [
                        {
                            "sheet": "Sheet",
                            "range": "B1",
                            "change_mode": "replace",
                            "reason": "fix it",
                        }
                    ]
                }
            )
            first = session.execute(script)
            rejected = session.execute(
                script,
                base_candidate_id=first["candidate_id"],
                confirm_preservation=True,
            )

        self.assertEqual(
            rejected["reason"],
            "preservation_confirmation_requires_specific_public_evidence",
        )
        self.assertFalse(rejected["execution_budget_consumed"])

    def test_model_declared_preserve_range_is_transactional(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            input_dir = root / "workspace"
            input_dir.mkdir()
            workbook = Workbook()
            sheet = workbook.active
            sheet["C7"] = "Year 1"
            sheet["C8"] = 10
            workbook.save(input_dir / "input.xlsx")
            workbook.close()

            def candidate(*, overwrite_year_one: bool) -> str:
                year_one = "book.active['C8'] = 99\n" if overwrite_year_one else ""
                return (
                    "import argparse\n"
                    "from pathlib import Path\n"
                    "from openpyxl import load_workbook\n"
                    "parser = argparse.ArgumentParser()\n"
                    "parser.add_argument('--input', required=True)\n"
                    "parser.add_argument('--output_path_dir', required=True)\n"
                    "args = parser.parse_args()\n"
                    "book = load_workbook(Path(args.input) / 'input.xlsx', data_only=False)\n"
                    + year_one
                    + "book.active['D8'] = 20\n"
                    "book.save(Path(args.output_path_dir) / 'candidate.xlsx')\n"
                    "book.close()\n"
                )

            session = CandidateProbeSession(
                workspace_root=input_dir,
                probe_root=root / "probes" / "session",
                max_executions=2,
                timeout_sec=30,
            )
            first = session.execute(candidate(overwrite_year_one=True))
            self.assertTrue(first["execution_verified"])
            session.configure_task_contract(
                {"preserve_targets": ["Year 1 column values (C7:C34)"]}
            )
            second = session.execute(
                candidate(overwrite_year_one=False),
                base_candidate_id=first["candidate_id"],
                revision_reason=(
                    "Restore C8 because the final task contract preserves the exact C7:C34 range."
                ),
            )

        self.assertFalse(first["execution_verified"])
        self.assertEqual(first["allowed_revision_cells"], ["Sheet!C8"])
        self.assertIn(
            "declared_preserve_violation:Sheet!C8",
            first["factual_blockers"],
        )
        self.assertTrue(second["revision_scope_conformance"], second)
        self.assertTrue(second["execution_verified"], second)

    def test_legacy_write_target_without_change_mode_keeps_prior_behavior(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            input_dir = root / "workspace"
            input_dir.mkdir()
            workbook = Workbook()
            workbook.active["A1"] = 1
            workbook.save(input_dir / "input.xlsx")
            workbook.close()
            session = CandidateProbeSession(
                workspace_root=input_dir,
                probe_root=root / "probes" / "session",
                max_executions=2,
                timeout_sec=30,
            )
            observation = session.execute(_workbook_write_script("A1", 2))
            session.configure_task_contract(
                {
                    "write_targets": [
                        {"sheet": "Sheet", "range": "A1", "status": "explicit"}
                    ]
                }
            )

        self.assertTrue(observation["execution_verified"], observation)
        self.assertEqual(
            observation["declared_effect_observation"]["status"],
            "not_declared",
        )
        self.assertIn(
            "write_target_1_missing_or_invalid_change_mode",
            session.declared_write_contract_issues,
        )

    def test_fill_blank_declaration_matches_a_blank_cell_write(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            input_dir = root / "workspace"
            input_dir.mkdir()
            workbook = Workbook()
            workbook.save(input_dir / "input.xlsx")
            workbook.close()
            session = CandidateProbeSession(
                workspace_root=input_dir,
                probe_root=root / "probes" / "session",
                max_executions=2,
                timeout_sec=30,
            )
            session.configure_task_contract(_write_contract("A1", "fill_blank"))
            observation = session.execute(_workbook_write_script("A1", 2))

        self.assertTrue(observation["execution_verified"], observation)
        effect = observation["declared_effect_observation"]
        self.assertEqual(effect["status"], "match")
        self.assertTrue(
            observation["artifacts"][0]["workbook_diff"]["changed_cells"][0][
                "before_blank"
            ]
        )

    def test_fill_blank_declaration_rejects_nonblank_overwrite(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            input_dir = root / "workspace"
            input_dir.mkdir()
            workbook = Workbook()
            workbook.active["A1"] = 1
            workbook.save(input_dir / "input.xlsx")
            workbook.close()
            session = CandidateProbeSession(
                workspace_root=input_dir,
                probe_root=root / "probes" / "session",
                max_executions=2,
                timeout_sec=30,
            )
            session.configure_task_contract(_write_contract("A1", "fill_blank"))
            observation = session.execute(_workbook_write_script("A1", 2))

        self.assertFalse(observation["execution_verified"], observation)
        effect = observation["declared_effect_observation"]
        self.assertEqual(effect["status"], "mismatch")
        self.assertEqual(
            effect["mismatches"][0]["code"],
            "fill_blank_overwrote_nonblank_value",
        )
        self.assertIn(
            "declared_effect_mismatch:fill_blank_overwrote_nonblank_value",
            observation["factual_blockers"],
        )
        self.assertEqual(observation["allowed_revision_cells"], [])

    def test_format_declaration_cannot_hide_a_value_change(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            input_dir = root / "workspace"
            input_dir.mkdir()
            workbook = Workbook()
            workbook.active["A1"] = 1
            workbook.save(input_dir / "input.xlsx")
            workbook.close()
            session = CandidateProbeSession(
                workspace_root=input_dir,
                probe_root=root / "probes" / "session",
                max_executions=2,
                timeout_sec=30,
            )
            session.configure_task_contract(_write_contract("A1", "format"))
            observation = session.execute(_workbook_write_script("A1", 2))

        self.assertFalse(observation["execution_verified"], observation)
        self.assertEqual(
            observation["declared_effect_observation"]["mismatches"][0]["code"],
            "format_target_changed_value",
        )

    def test_replace_declaration_allows_an_intentional_value_change(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            input_dir = root / "workspace"
            input_dir.mkdir()
            workbook = Workbook()
            workbook.active["A1"] = 1
            workbook.save(input_dir / "input.xlsx")
            workbook.close()
            session = CandidateProbeSession(
                workspace_root=input_dir,
                probe_root=root / "probes" / "session",
                max_executions=2,
                timeout_sec=30,
            )
            session.configure_task_contract(_write_contract("A1", "replace"))
            observation = session.execute(_workbook_write_script("A1", 2))

        self.assertTrue(observation["execution_verified"], observation)
        self.assertEqual(
            observation["declared_effect_observation"]["status"],
            "match",
        )

    def test_complete_write_declaration_reports_out_of_scope_change(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            input_dir = root / "workspace"
            input_dir.mkdir()
            workbook = Workbook()
            workbook.active["A1"] = 1
            workbook.save(input_dir / "input.xlsx")
            workbook.close()
            session = CandidateProbeSession(
                workspace_root=input_dir,
                probe_root=root / "probes" / "session",
                max_executions=2,
                timeout_sec=30,
            )
            session.configure_task_contract(_write_contract("B1", "fill_blank"))
            observation = session.execute(_workbook_write_script("A1", 2))

        effect = observation["declared_effect_observation"]
        self.assertFalse(observation["execution_verified"], observation)
        self.assertEqual(
            effect["mismatches"][0]["code"],
            "change_outside_declared_write_targets",
        )
        self.assertEqual(effect["mismatches"][0]["cell"], "Sheet!A1")

    def test_final_contract_rechecks_an_earlier_candidate_retroactively(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            input_dir = root / "workspace"
            input_dir.mkdir()
            workbook = Workbook()
            workbook.active["A1"] = 1
            workbook.save(input_dir / "input.xlsx")
            workbook.close()
            session = CandidateProbeSession(
                workspace_root=input_dir,
                probe_root=root / "probes" / "session",
                max_executions=2,
                timeout_sec=30,
            )
            observation = session.execute(_workbook_write_script("A1", 2))
            self.assertTrue(observation["execution_verified"])
            session.configure_task_contract(_write_contract("B1", "fill_blank"))
            saved = json.loads(
                (root / "probes" / "session" / "p1" / "candidate.json").read_text(
                    encoding="utf-8"
                )
            )

        self.assertFalse(observation["execution_verified"], observation)
        self.assertEqual(
            observation["declared_effect_observation"]["status"],
            "mismatch",
        )
        self.assertEqual(saved["declared_effect_observation"]["status"], "mismatch")

    def test_omitted_typed_write_declaration_is_retained_without_new_issue(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            input_dir = root / "workspace"
            input_dir.mkdir()
            workbook = Workbook()
            workbook.active["A1"] = 1
            workbook.save(input_dir / "input.xlsx")
            workbook.close()
            session = CandidateProbeSession(
                workspace_root=input_dir,
                probe_root=root / "probes" / "session",
                max_executions=2,
                timeout_sec=30,
            )
            session.configure_task_contract(_write_contract("B1", "fill_blank"))
            observation = session.execute(_workbook_write_script("A1", 2))
            session.configure_task_contract({})

        self.assertFalse(observation["execution_verified"], observation)
        self.assertEqual(session.declared_write_targets[0]["range"], "B1")
        self.assertNotIn(
            "prior_typed_write_declaration_retained_after_candidate_execution",
            session.declared_write_contract_issues,
        )

    def test_explicit_empty_write_declaration_clears_prior_targets(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            input_dir = root / "workspace"
            input_dir.mkdir()
            workbook = Workbook()
            workbook.active["A1"] = 1
            workbook.save(input_dir / "input.xlsx")
            workbook.close()
            session = CandidateProbeSession(
                workspace_root=input_dir,
                probe_root=root / "probes" / "session",
                max_executions=2,
                timeout_sec=30,
            )
            session.configure_task_contract(_write_contract("B1", "fill_blank"))
            observation = session.execute(_workbook_write_script("A1", 2))
            session.configure_task_contract({"write_targets": []})

        self.assertEqual(session.declared_write_targets, [])
        self.assertEqual(
            observation["declared_effect_observation"]["status"],
            "not_declared",
        )

    def test_declared_effect_match_adds_no_model_review_call(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            input_dir = root / "workspace"
            input_dir.mkdir()
            workbook = Workbook()
            workbook.save(input_dir / "input.xlsx")
            workbook.close()
            script = _workbook_write_script("A1", 2)
            session = CandidateProbeSession(
                workspace_root=input_dir,
                probe_root=root / "probes" / "session",
                max_executions=2,
                timeout_sec=30,
            )
            artifacts = SDKProcessingArtifacts()
            payload = SDKProcessingPayload(
                final_script=script,
                task_contract=_write_contract("A1", "fill_blank"),
            )

            with patch(
                "tableflow.processing.agents.orchestrator._query_and_drain_with_provider_retry"
            ) as confirmation_query:
                confirmed = asyncio.run(
                    _confirm_probed_final_script(
                        client=object(),
                        payload=payload,
                        artifacts=artifacts,
                        session=session,
                        prompt_payload={},
                        graph_session=OperationGraphSession(
                            public_task="Fill Sheet A1.",
                            workbook_entities=[],
                        ),
                    )
                )

        confirmation_query.assert_not_called()
        self.assertTrue(confirmed.candidate_probe_validation["execution_verified"])
        self.assertEqual(
            session.executions[0]["declared_effect_observation"]["status"],
            "match",
        )

    def test_profile_hint_requires_review_but_not_a_write(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            input_dir = root / "workspace"
            input_dir.mkdir()
            workbook = Workbook()
            workbook.save(input_dir / "input.xlsx")
            workbook.close()
            session = CandidateProbeSession(
                workspace_root=input_dir,
                probe_root=root / "probes" / "session",
                max_executions=2,
                timeout_sec=30,
            )
            session.configure_harness_write_hints(
                [{"sheet": "Sheet", "range": "A1", "source": "profile"}]
            )
            session.configure_task_contract(_write_contract("B1", "fill_blank"))
            observation = session.execute(_workbook_write_script("B1", 2))

            self.assertFalse(observation["execution_verified"], observation)
            self.assertEqual(
                observation["write_scope_reconciliation"]["status"],
                "needs_reconciliation",
            )
            self.assertEqual(
                observation["write_scope_reconciliation"]["issues"][0]["code"],
                "unreviewed_harness_search_hint",
            )

            session.configure_task_contract(
                {
                    **_write_contract("B1", "fill_blank"),
                    "search_hint_decisions": [
                        {
                            "sheet": "Sheet",
                            "range": "A1",
                            "decision": "no_change",
                            "reason": "inspected A1 and it is outside the requested output",
                        }
                    ],
                }
            )

        self.assertTrue(observation["execution_verified"], observation)
        self.assertEqual(
            observation["write_scope_reconciliation"]["status"],
            "reconciled",
        )
        self.assertEqual(
            observation["write_scope_reconciliation"]["harness_hint_reviews"][0][
                "disposition"
            ],
            "no_change",
        )

    def test_harness_only_write_receives_one_model_review_without_reexecution(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            input_dir = root / "workspace"
            input_dir.mkdir()
            workbook = Workbook()
            workbook.save(input_dir / "input.xlsx")
            workbook.close()
            session = CandidateProbeSession(
                workspace_root=input_dir,
                probe_root=root / "probes" / "session",
                max_executions=2,
                timeout_sec=30,
            )
            session.configure_harness_write_hints(
                [{"sheet": "Sheet", "range": "A1", "source": "profile"}]
            )
            script = _workbook_write_script("A1", 2)
            observation = session.execute(script)
            reviewed = session.execute(
                script,
                base_candidate_id=observation["candidate_id"],
                revision_reason=(
                    "The public task and inspected A1 evidence require this exact write."
                ),
                confirm_observed_risks=True,
            )

        self.assertFalse(
            bool(observation.get("confirmation_only")),
            observation,
        )
        self.assertTrue(reviewed["execution_verified"], reviewed)
        self.assertTrue(reviewed["confirmation_only"])
        self.assertFalse(reviewed["execution_budget_consumed"])
        self.assertEqual(len(session.executions), 1)
        self.assertEqual(
            reviewed["write_scope_reconciliation"]["harness_hint_reviews"][0][
                "disposition"
            ],
            "harness_hint_observed_write",
        )
        self.assertEqual(
            reviewed["write_scope_reconciliation"]["review_risks"][0]["code"],
            "observed_write_supported_only_by_harness_hint",
        )

    def test_scope_confirmation_requires_recorded_range_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            input_dir = root / "workspace"
            input_dir.mkdir()
            workbook = Workbook()
            workbook.save(input_dir / "input.xlsx")
            workbook.close()
            session = CandidateProbeSession(
                workspace_root=input_dir,
                probe_root=root / "probes" / "session",
                max_executions=2,
                timeout_sec=30,
            )
            session.configure_harness_write_hints(
                [{"sheet": "Sheet", "range": "A1", "source": "profile"}]
            )
            session.require_grounded_scope_confirmation = True
            script = _workbook_write_script("A1", 2)
            observation = session.execute(script)
            rejected = session.execute(
                script,
                base_candidate_id=observation["candidate_id"],
                revision_reason=(
                    "The rewritten declaration says that A1 is the intended target."
                ),
                confirm_observed_risks=True,
            )
            incumbent = session.best_available_candidate()

        self.assertEqual(
            rejected["reason"],
            "scope_confirmation_requires_grounded_evidence",
        )
        self.assertFalse(rejected["execution_budget_consumed"])
        self.assertEqual(len(session.executions), 1)
        self.assertIsNotNone(incumbent)
        self.assertEqual(incumbent[0], observation["candidate_id"])

    def test_search_hint_decision_must_name_the_exact_supplied_range(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            input_dir = root / "workspace"
            input_dir.mkdir()
            workbook = Workbook()
            workbook.save(input_dir / "input.xlsx")
            workbook.close()
            session = CandidateProbeSession(
                workspace_root=input_dir,
                probe_root=root / "probes" / "session",
                max_executions=2,
                timeout_sec=30,
            )
            session.configure_harness_write_hints(
                [{"sheet": "Sheet", "range": "A1", "source": "profile"}]
            )
            session.configure_task_contract(
                {
                    **_write_contract("B1", "fill_blank"),
                    "search_hint_decisions": [
                        {
                            "sheet": "Sheet",
                            "range": "A1:B1",
                            "decision": "no_change",
                            "reason": "one broad declaration should not dismiss two areas",
                        }
                    ],
                }
            )
            observation = session.execute(_workbook_write_script("B1", 2))

        self.assertFalse(observation["execution_verified"], observation)
        issue_codes = {
            item["code"]
            for item in observation["write_scope_reconciliation"]["issues"]
        }
        self.assertIn(
            "search_hint_decision_does_not_match_supplied_hint",
            issue_codes,
        )
        self.assertIn("unreviewed_harness_search_hint", issue_codes)

    def test_search_hint_decision_requires_an_evidence_reason(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            input_dir = root / "workspace"
            input_dir.mkdir()
            workbook = Workbook()
            workbook.save(input_dir / "input.xlsx")
            workbook.close()
            session = CandidateProbeSession(
                workspace_root=input_dir,
                probe_root=root / "probes" / "session",
                max_executions=2,
                timeout_sec=30,
            )
            session.configure_harness_write_hints(
                [{"sheet": "Sheet", "range": "A1", "source": "profile"}]
            )
            session.configure_task_contract(
                {
                    **_write_contract("B1", "fill_blank"),
                    "search_hint_decisions": [
                        {
                            "sheet": "Sheet",
                            "range": "A1",
                            "decision": "no_change",
                            "reason": "",
                        }
                    ],
                }
            )
            observation = session.execute(_workbook_write_script("B1", 2))

        self.assertFalse(observation["execution_verified"], observation)
        invalid = observation["write_scope_reconciliation"]["issues"][0]
        self.assertEqual(invalid["code"], "invalid_search_hint_decision")
        self.assertEqual(
            invalid["detail"],
            "search_hint_decision_1_reason_required",
        )

    def test_scope_scan_is_complete_only_when_every_workbook_is_scanned(self) -> None:
        target = {
            "sheet": "Sheet",
            "range": "A1",
            "min_col": 1,
            "min_row": 1,
            "max_col": 1,
            "max_row": 1,
        }
        observation = {
            "artifacts": [
                {
                    "kind": "workbook",
                    "workbook_diff": {
                        "write_scope_scan": {
                            "scan_complete": True,
                            "scope_ranges": [{"sheet": "Sheet", "range": "A1"}],
                            "range_hit_counts": [
                                {
                                    "sheet": "Sheet",
                                    "range": "A1",
                                    "changed_cell_count": 0,
                                }
                            ],
                            "outside_scope_change_count": 0,
                            "outside_scope_changes": [],
                        }
                    },
                },
                {
                    "kind": "workbook",
                    "workbook_diff": {
                        "applicable": False,
                        "reason": "source_workbook_ambiguous_or_missing",
                    },
                },
            ]
        }

        reconciliation = _reconcile_write_scope(
            observation,
            declared_targets=[target],
            harness_hints=[],
            hint_decisions=[],
            decision_issues=[],
        )

        self.assertFalse(reconciliation["boundary_scan_complete"])

    def test_profile_model_intersection_is_not_a_mandatory_full_write(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            input_dir = root / "workspace"
            input_dir.mkdir()
            workbook = Workbook()
            workbook.save(input_dir / "input.xlsx")
            workbook.close()
            session = CandidateProbeSession(
                workspace_root=input_dir,
                probe_root=root / "probes" / "session",
                max_executions=2,
                timeout_sec=30,
            )
            session.configure_harness_write_hints(
                [{"sheet": "Sheet", "range": "A1:C1", "source": "profile"}]
            )
            session.configure_task_contract(_write_contract("B1:D1", "fill_blank"))
            observation = session.execute(_workbook_write_script("B1", 2))

        reconciliation = observation["write_scope_reconciliation"]
        self.assertTrue(observation["execution_verified"], observation)
        self.assertEqual(reconciliation["consensus_ranges"][0]["range"], "B1:C1")
        self.assertEqual(
            reconciliation["harness_hint_reviews"][0]["observed_changed_cell_count"],
            1,
        )

    def test_high_impact_model_only_write_receives_one_review(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            input_dir = root / "workspace"
            input_dir.mkdir()
            workbook = Workbook()
            workbook.active["A1"] = "=1+1"
            workbook.save(input_dir / "input.xlsx")
            workbook.close()
            session = CandidateProbeSession(
                workspace_root=input_dir,
                probe_root=root / "probes" / "session",
                max_executions=2,
                timeout_sec=30,
            )
            session.configure_harness_write_hints(
                [{"sheet": "Sheet", "range": "B1", "source": "profile"}]
            )
            session.record_sheet_inspection(
                workbook="input.xlsx",
                sheet="Sheet",
                returned_range="A1:B1",
            )
            session.configure_task_contract(
                {
                    **_write_contract("A1", "replace"),
                    "search_hint_decisions": [
                        {
                            "sheet": "Sheet",
                            "range": "B1",
                            "decision": "no_change",
                            "reason": "inspection found no requested output in B1",
                        }
                    ],
                }
            )
            script = _workbook_write_script("A1", "=2+2")
            observation = session.execute(script)
            session.require_grounded_scope_confirmation = True
            reviewed = session.execute(
                script,
                base_candidate_id=observation["candidate_id"],
                revision_reason=(
                    "The public task and inspected formula pattern require replacing A1."
                ),
                confirm_observed_risks=True,
                confirmation_evidence=[
                    {
                        "source": "inspect_sheet",
                        "workbook": "input.xlsx",
                        "sheet": "Sheet",
                        "range": "A1",
                        "reason": "The inspected formula cell is the exact disputed target.",
                    }
                ],
            )

        self.assertEqual(
            observation["write_scope_reconciliation"]["review_risks"][0]["code"],
            "high_impact_model_only_write",
        )
        self.assertTrue(reviewed["execution_verified"], reviewed)
        self.assertTrue(reviewed["confirmation_only"])
        self.assertEqual(len(session.executions), 1)

    def test_model_can_revise_its_scope_declaration_without_reexecution(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            input_dir = root / "workspace"
            input_dir.mkdir()
            workbook = Workbook()
            workbook.save(input_dir / "input.xlsx")
            workbook.close()
            session = CandidateProbeSession(
                workspace_root=input_dir,
                probe_root=root / "probes" / "session",
                max_executions=2,
                timeout_sec=30,
            )
            session.configure_harness_write_hints(
                [{"sheet": "Sheet", "range": "A1", "source": "profile"}]
            )
            session.configure_task_contract(
                {
                    **_write_contract("B1", "fill_blank"),
                    "search_hint_decisions": [
                        {
                            "sheet": "Sheet",
                            "range": "A1",
                            "decision": "no_change",
                            "reason": "inspection found A1 outside the requested output",
                        }
                    ],
                }
            )
            observation = session.execute(_workbook_write_script("C1", 2))
            self.assertFalse(observation["execution_verified"], observation)
            self.assertEqual(len(session.executions), 1)

            session.configure_task_contract(
                {
                    **_write_contract("C1", "fill_blank"),
                    "search_hint_decisions": [
                        {
                            "sheet": "Sheet",
                            "range": "A1",
                            "decision": "no_change",
                            "reason": "inspection found A1 outside the requested output",
                        }
                    ],
                }
            )

        self.assertTrue(observation["execution_verified"], observation)
        self.assertEqual(len(session.executions), 1)
        self.assertFalse(
            observation["write_scope_reconciliation"]["boundary_scan_complete"]
        )

    def test_change_outside_profile_model_union_is_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            input_dir = root / "workspace"
            input_dir.mkdir()
            workbook = Workbook()
            workbook.save(input_dir / "input.xlsx")
            workbook.close()
            session = CandidateProbeSession(
                workspace_root=input_dir,
                probe_root=root / "probes" / "session",
                max_executions=2,
                timeout_sec=30,
            )
            session.configure_harness_write_hints(
                [{"sheet": "Sheet", "range": "A1", "source": "profile"}]
            )
            session.configure_task_contract(
                {
                    **_write_contract("B1", "fill_blank"),
                    "search_hint_decisions": [
                        {
                            "sheet": "Sheet",
                            "range": "A1",
                            "decision": "no_change",
                            "reason": "inspected and intentionally preserved",
                        }
                    ],
                }
            )
            observation = session.execute(_workbook_write_script("C1", 2))

        self.assertFalse(observation["execution_verified"], observation)
        scope = observation["write_scope_reconciliation"]
        self.assertEqual(scope["status"], "mismatch")
        self.assertEqual(
            scope["issues"][0]["code"],
            "change_outside_combined_write_envelope",
        )
        self.assertTrue(scope["boundary_scan_complete"])

    def test_declared_and_profile_row_cannot_silently_shift_by_one(self) -> None:
        """Reject an observed off-by-one write outside corroborated scope.

        This is an artifact fact rather than a business-semantics judgment:
        the model declaration and profile hint agree on row 29, while the
        observed workbook diff proves a row-30 write.
        """

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            input_dir = root / "workspace"
            input_dir.mkdir()
            workbook = Workbook()
            workbook.save(input_dir / "input.xlsx")
            workbook.close()
            session = CandidateProbeSession(
                workspace_root=input_dir,
                probe_root=root / "probes" / "session",
                max_executions=2,
                timeout_sec=30,
            )
            session.configure_harness_write_hints(
                [{"sheet": "Sheet", "range": "C29:L29", "source": "profile"}]
            )
            session.configure_task_contract(
                _write_contract("C29:L29", "fill_blank")
            )
            observation = session.execute(_workbook_write_script("C30", "=1"))

        self.assertFalse(observation["execution_verified"], observation)
        scope = observation["write_scope_reconciliation"]
        self.assertEqual(scope["status"], "mismatch")
        self.assertEqual(
            scope["issues"][0]["code"],
            "change_outside_combined_write_envelope",
        )
        self.assertTrue(scope["boundary_scan_complete"])

    def test_no_change_hint_decision_cannot_hide_an_observed_write(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            input_dir = root / "workspace"
            input_dir.mkdir()
            workbook = Workbook()
            workbook.save(input_dir / "input.xlsx")
            workbook.close()
            session = CandidateProbeSession(
                workspace_root=input_dir,
                probe_root=root / "probes" / "session",
                max_executions=2,
                timeout_sec=30,
            )
            session.configure_harness_write_hints(
                [{"sheet": "Sheet", "range": "A1", "source": "profile"}]
            )
            session.configure_task_contract(
                {
                    "search_hint_decisions": [
                        {
                            "sheet": "Sheet",
                            "range": "A1",
                            "decision": "no_change",
                            "reason": "inspected and intentionally preserved",
                        }
                    ]
                }
            )
            observation = session.execute(_workbook_write_script("A1", 2))

        self.assertFalse(observation["execution_verified"], observation)
        self.assertEqual(
            observation["write_scope_reconciliation"]["issues"][0]["code"],
            "changed_search_hint_declared_no_change",
        )

    def test_final_contract_can_reconcile_a_proactive_candidate_scope(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            input_dir = root / "workspace"
            input_dir.mkdir()
            workbook = Workbook()
            workbook.save(input_dir / "input.xlsx")
            workbook.close()
            session = CandidateProbeSession(
                workspace_root=input_dir,
                probe_root=root / "probes" / "session",
                max_executions=2,
                timeout_sec=30,
            )
            session.configure_harness_write_hints(
                [{"sheet": "Sheet", "range": "A1", "source": "profile"}]
            )
            observation = session.execute(_workbook_write_script("B1", 2))
            self.assertFalse(observation["execution_verified"], observation)

            session.configure_task_contract(
                {
                    **_write_contract("B1", "fill_blank"),
                    "search_hint_decisions": [
                        {
                            "sheet": "Sheet",
                            "range": "A1",
                            "decision": "no_change",
                            "reason": "inspected and intentionally preserved",
                        }
                    ],
                }
            )

        self.assertTrue(observation["execution_verified"], observation)
        self.assertFalse(
            observation["write_scope_reconciliation"]["boundary_scan_complete"]
        )

    def test_declared_effect_mismatch_returns_local_diff_for_one_correction(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            input_dir = root / "workspace"
            input_dir.mkdir()
            workbook = Workbook()
            workbook.active["A1"] = 1
            workbook.save(input_dir / "input.xlsx")
            workbook.close()
            first_script = _workbook_write_script("A1", 2)
            revised_script = _workbook_write_script("B1", 2)
            contract = _write_contract("B1", "fill_blank")
            session = CandidateProbeSession(
                workspace_root=input_dir,
                probe_root=root / "probes" / "session",
                max_executions=2,
                timeout_sec=30,
            )
            artifacts = SDKProcessingArtifacts()

            async def confirm_query(_client, prompt, _artifacts):
                self.assertIn("change_outside_declared_write_targets", prompt)
                self.assertIn('"cell": "Sheet!A1"', prompt)
                result = {
                    "summary": "moved the write to the declared blank target",
                    "task_contract": contract,
                    "task_formula_graph": None,
                    "final_script": revised_script,
                    "output_files": ["candidate.xlsx"],
                    "self_checks": [],
                    "assumptions": [],
                }
                return f"```json\n{json.dumps(result)}\n```", None

            with patch(
                "tableflow.processing.agents.orchestrator._query_and_drain_with_provider_retry",
                side_effect=confirm_query,
            ) as confirmation_query:
                confirmed = asyncio.run(
                    _confirm_probed_final_script(
                        client=object(),
                        payload=SDKProcessingPayload(
                            final_script=first_script,
                            task_contract=contract,
                        ),
                        artifacts=artifacts,
                        session=session,
                        prompt_payload={},
                        graph_session=OperationGraphSession(
                            public_task="Fill Sheet B1.",
                            workbook_entities=[],
                        ),
                    )
                )

        confirmation_query.assert_called_once()
        self.assertEqual(len(session.executions), 2)
        self.assertEqual(
            session.executions[0]["declared_effect_observation"]["status"],
            "mismatch",
        )
        self.assertEqual(
            session.executions[1]["declared_effect_observation"]["status"],
            "match",
        )
        self.assertTrue(confirmed.candidate_probe_validation["execution_verified"])

    def test_declaration_repair_that_surfaces_scope_risk_gets_one_closure_turn(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            input_dir = root / "workspace"
            input_dir.mkdir()
            workbook = Workbook()
            workbook.active["A1"] = 1
            workbook.save(input_dir / "input.xlsx")
            workbook.close()
            script = _workbook_write_script("A1", 2)
            initial_contract = {
                **_write_contract("B1", "fill_blank"),
                "preserve_targets": ["A1"],
            }
            corrected_contract = {
                **_write_contract("A1", "replace"),
                "search_hint_decisions": [
                    {
                        "sheet": "Sheet",
                        "range": "B1",
                        "decision": "no_change",
                        "reason": "The inspected B1 cell is not part of the observed output.",
                    }
                ],
            }
            session = CandidateProbeSession(
                workspace_root=input_dir,
                probe_root=root / "probes" / "session",
                max_executions=2,
                timeout_sec=30,
                public_task="Update the requested workbook calculation.",
            )
            session.configure_harness_write_hints(
                [{"sheet": "Sheet", "range": "B1", "source": "profile"}]
            )
            session.record_sheet_inspection(
                workbook="input.xlsx",
                sheet="Sheet",
                returned_range="A1:B1",
            )
            artifacts = SDKProcessingArtifacts()
            query_round = 0

            async def confirm_query(_client, prompt, _artifacts):
                nonlocal query_round
                query_round += 1
                latest = session.executions[-1]
                if query_round == 1:
                    self.assertIn("change_outside_combined_write_envelope", prompt)
                    session.configure_write_targets(corrected_contract["write_targets"])
                    declaration_update = session.execute(
                        script,
                        base_candidate_id=latest["candidate_id"],
                        revision_reason=(
                            "The executed diff shows that the initial B1 declaration was inaccurate."
                        ),
                    )
                    self.assertEqual(
                        declaration_update["reason"],
                        "revision_script_is_unchanged",
                    )
                else:
                    self.assertIn("confirmation_evidence", prompt)
                    reviewed = session.execute(
                        script,
                        base_candidate_id=latest["candidate_id"],
                        revision_reason=(
                            "The inspected A1:B1 page contains the disputed A1 transition."
                        ),
                        confirm_observed_risks=True,
                        confirmation_evidence=[
                            {
                                "source": "inspect_sheet",
                                "workbook": "input.xlsx",
                                "sheet": "Sheet",
                                "range": "A1",
                                "reason": (
                                    "The exact returned page contains the disputed A1 cell."
                                ),
                            }
                        ],
                    )
                    self.assertTrue(reviewed["execution_verified"], reviewed)
                result = {
                    "summary": "kept the executed candidate after grounded review",
                    "task_contract": corrected_contract,
                    "task_formula_graph": None,
                    "final_script": script,
                    "output_files": ["candidate.xlsx"],
                    "self_checks": [],
                    "assumptions": [],
                }
                return f"```json\n{json.dumps(result)}\n```", None

            with patch(
                "tableflow.processing.agents.orchestrator._query_and_drain_with_provider_retry",
                side_effect=confirm_query,
            ) as confirmation_query:
                confirmed = asyncio.run(
                    _confirm_probed_final_script(
                        client=object(),
                        payload=SDKProcessingPayload(
                            final_script=script,
                            task_contract=initial_contract,
                        ),
                        artifacts=artifacts,
                        session=session,
                        prompt_payload={},
                        graph_session=OperationGraphSession(
                            public_task="Update the requested workbook calculation.",
                            workbook_entities=[],
                        ),
                    )
                )

        self.assertEqual(confirmation_query.call_count, 2)
        self.assertEqual(len(session.executions), 1)
        self.assertTrue(confirmed.candidate_probe_validation["execution_verified"])
        self.assertEqual(
            artifacts.payload_parse_reports[-1]["stage"],
            "same_session_candidate_scope_review_closure",
        )

    def test_verified_candidate_is_terminal_without_objective_failure(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            input_dir = root / "workspace"
            input_dir.mkdir()
            workbook = Workbook()
            workbook.active["A1"] = 5
            workbook.save(input_dir / "input.xlsx")
            workbook.close()

            def candidate(value: int) -> str:
                return (
                    "import argparse\n"
                    "from pathlib import Path\n"
                    "from openpyxl import load_workbook\n"
                    "parser = argparse.ArgumentParser()\n"
                    "parser.add_argument('--input', required=True)\n"
                    "parser.add_argument('--output_path_dir', required=True)\n"
                    "args = parser.parse_args()\n"
                    "book = load_workbook(Path(args.input) / 'input.xlsx', data_only=False)\n"
                    f"book.active['B1'] = {value}\n"
                    "book.save(Path(args.output_path_dir) / 'candidate.xlsx')\n"
                    "book.close()\n"
                )

            first_script = candidate(10)
            second_script = candidate(15)
            session = CandidateProbeSession(
                workspace_root=input_dir,
                probe_root=root / "probes" / "session",
                max_executions=2,
                timeout_sec=30,
            )

            first = session.execute(first_script)
            missing_lineage = session.execute(second_script)
            unchanged = session.execute(
                first_script,
                base_candidate_id=first["candidate_id"],
                revision_reason="The observed output needs a corrected value.",
            )
            blocked = session.execute(
                second_script,
                base_candidate_id=first["candidate_id"],
                revision_reason="The observed B1 value does not match the public calculation.",
            )

            self.assertEqual(
                missing_lineage["reason"],
                "revision_requires_base_candidate_id",
            )
            self.assertFalse(missing_lineage["execution_budget_consumed"])
            self.assertEqual(unchanged["reason"], "revision_script_is_unchanged")
            self.assertFalse(unchanged["execution_budget_consumed"])
            self.assertEqual(
                blocked["reason"],
                "verified_candidate_is_terminal",
            )
            self.assertFalse(blocked["execution_budget_consumed"])
            self.assertTrue(first["execution_verified"], first)
            self.assertEqual(first["remaining_executions"], 1)
            workbook_diff = first["artifacts"][0]["workbook_diff"]
            self.assertEqual(workbook_diff["changed_cell_count"], 1)
            self.assertEqual(workbook_diff["changed_cells"][0]["cell"], "Sheet!B1")
            self.assertTrue(
                session.validation_for_script(first_script)["execution_verified"]
            )
            self.assertFalse(
                session.validation_for_script(candidate(20))["execution_verified"]
            )
            self.assertEqual(len(session.report()["candidates"]), 1)

    def test_unresolved_repair_keeps_earliest_recoverable_artifact(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            input_dir = root / "workspace"
            input_dir.mkdir()
            workbook = Workbook()
            workbook.active["A1"] = 1
            workbook.save(input_dir / "input.xlsx")
            workbook.close()

            def candidate(*, b1: int) -> str:
                return (
                    "import argparse\n"
                    "from pathlib import Path\n"
                    "from openpyxl import load_workbook\n"
                    "parser = argparse.ArgumentParser()\n"
                    "parser.add_argument('--input', required=True)\n"
                    "parser.add_argument('--output_path_dir', required=True)\n"
                    "args = parser.parse_args()\n"
                    "book = load_workbook(Path(args.input) / 'input.xlsx')\n"
                    f"book.active['B1'] = {b1}\n"
                    + "book.save(Path(args.output_path_dir) / 'output.xlsx')\n"
                    "book.close()\n"
                    "raise AssertionError('public self-check still fails')\n"
                )

            first_script = candidate(b1=1)
            unresolved_revision = candidate(b1=2)
            session = CandidateProbeSession(
                workspace_root=input_dir,
                probe_root=root / "probes" / "session",
                max_executions=2,
                timeout_sec=30,
            )
            first = session.execute(first_script)
            second = session.execute(
                unresolved_revision,
                base_candidate_id=first["candidate_id"],
                revision_reason="The first candidate self-check failed.",
            )

            self.assertTrue(first["artifact_usable"])
            self.assertFalse(second["execution_verified"])
            self.assertTrue(second["artifact_usable"])
            self.assertIn(
                "candidate_execution_failed",
                second["factual_blockers"],
            )
            selected_id, selected_script, reason = session.best_available_candidate() or (
                "",
                "",
                "",
            )
            self.assertEqual(selected_id, first["candidate_id"])
            self.assertEqual(selected_script, first_script)
            self.assertIn("earliest_recoverable_artifact", reason)

    def test_candidate_diff_ignores_workbook_local_style_ids(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            input_dir = root / "workspace"
            input_dir.mkdir()
            workbook = Workbook()
            workbook.active["A1"] = "styled"
            bold_font = copy(workbook.active["A1"].font)
            bold_font.bold = True
            workbook.active["A1"].font = bold_font
            workbook.save(input_dir / "input.xlsx")
            workbook.close()
            script = (
                "import argparse\n"
                "from pathlib import Path\n"
                "from openpyxl import load_workbook\n"
                "parser = argparse.ArgumentParser()\n"
                "parser.add_argument('--input', required=True)\n"
                "parser.add_argument('--output_path_dir', required=True)\n"
                "args = parser.parse_args()\n"
                "book = load_workbook(Path(args.input) / 'input.xlsx')\n"
                "book.save(Path(args.output_path_dir) / 'output.xlsx')\n"
                "book.close()\n"
            )
            observation = CandidateProbeSession(
                workspace_root=input_dir,
                probe_root=root / "probes" / "session",
                max_executions=1,
                timeout_sec=30,
            ).execute(script)

            workbook_diff = observation["artifacts"][0]["workbook_diff"]
            self.assertEqual(workbook_diff["changed_cell_count"], 0)
            self.assertEqual(workbook_diff["style_change_count"], 0)
            self.assertIn("sample truncation does not mean", workbook_diff["changed_cells_policy"])

    def test_same_session_confirmation_executes_the_revised_final_script(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            input_dir = root / "workspace"
            input_dir.mkdir()
            (input_dir / "input.csv").write_text("value\n1\n", encoding="utf-8")

            def candidate(value: int, *, fail_after_write: bool = False) -> str:
                return (
                    "import argparse\n"
                    "from pathlib import Path\n"
                    "parser = argparse.ArgumentParser()\n"
                    "parser.add_argument('--input', required=True)\n"
                    "parser.add_argument('--output_path_dir', required=True)\n"
                    "args = parser.parse_args()\n"
                    f"(Path(args.output_path_dir) / 'result.csv').write_text('value\\n{value}\\n')\n"
                    + (
                        "raise AssertionError('candidate self-check failed')\n"
                        if fail_after_write
                        else ""
                    )
                )

            first_script = candidate(1, fail_after_write=True)
            revised_script = candidate(2)
            session = CandidateProbeSession(
                workspace_root=input_dir,
                probe_root=root / "probes" / "session",
                max_executions=2,
                timeout_sec=30,
            )
            first = session.execute(first_script)
            artifacts = SDKProcessingArtifacts()

            async def confirm_query(_client, _prompt, _artifacts):
                session.execute(
                    revised_script,
                    base_candidate_id=first["candidate_id"],
                    revision_reason="The first candidate observation exposed the wrong output value.",
                )
                payload = {
                    "summary": "revised and re-executed",
                    "task_contract": {},
                    "task_formula_graph": None,
                    "final_script": revised_script,
                    "output_files": ["result.csv"],
                    "self_checks": [],
                    "assumptions": [],
                }
                return f"```json\n{json.dumps(payload)}\n```", None

            with patch(
                "tableflow.processing.agents.orchestrator._query_and_drain_with_provider_retry",
                side_effect=confirm_query,
            ):
                confirmed = asyncio.run(
                    _confirm_probed_final_script(
                        client=object(),
                        payload=SDKProcessingPayload(final_script=revised_script),
                        artifacts=artifacts,
                        session=session,
                        prompt_payload={},
                        graph_session=OperationGraphSession(
                            public_task="Write the corrected value.",
                            workbook_entities=[],
                        ),
                    )
                )

            self.assertEqual(confirmed.final_script, revised_script)
            self.assertTrue(
                confirmed.candidate_probe_validation["execution_verified"]
            )
            self.assertEqual(len(session.executions), 2)
            self.assertEqual(
                artifacts.payload_parse_reports[-1]["stage"],
                "same_session_candidate_factual_repair",
            )

    def test_unprobed_successful_final_script_is_terminal(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            input_dir = root / "workspace"
            input_dir.mkdir()
            (input_dir / "input.csv").write_text("value\n1\n", encoding="utf-8")
            script = (
                "import argparse\n"
                "from pathlib import Path\n"
                "parser = argparse.ArgumentParser()\n"
                "parser.add_argument('--input', required=True)\n"
                "parser.add_argument('--output_path_dir', required=True)\n"
                "args = parser.parse_args()\n"
                "(Path(args.output_path_dir) / 'result.csv').write_text('value\\n1\\n')\n"
            )
            session = CandidateProbeSession(
                workspace_root=input_dir,
                probe_root=root / "probes" / "session",
                max_executions=2,
                timeout_sec=30,
            )
            artifacts = SDKProcessingArtifacts()

            with patch(
                "tableflow.processing.agents.orchestrator._query_and_drain_with_provider_retry",
            ) as confirmation_query:
                confirmed = asyncio.run(
                    _confirm_probed_final_script(
                        client=object(),
                        payload=SDKProcessingPayload(final_script=script),
                        artifacts=artifacts,
                        session=session,
                        prompt_payload={},
                        graph_session=OperationGraphSession(
                            public_task="Copy the value.",
                            workbook_entities=[],
                        ),
                    )
                )

            confirmation_query.assert_not_called()
            self.assertEqual(confirmed.final_script, script)
            self.assertTrue(confirmed.candidate_probe_validation["execution_verified"])
            self.assertEqual(len(session.executions), 1)
            self.assertEqual(session.remaining_executions, 1)
            self.assertEqual(artifacts.payload_parse_reports, [])

    def test_failed_unprobed_script_gets_one_grounded_revision(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            input_dir = root / "workspace"
            input_dir.mkdir()
            (input_dir / "input.csv").write_text("value\n1\n", encoding="utf-8")

            def candidate(value: int, *, fail: bool = False) -> str:
                return (
                    "import argparse\n"
                    "from pathlib import Path\n"
                    "parser = argparse.ArgumentParser()\n"
                    "parser.add_argument('--input', required=True)\n"
                    "parser.add_argument('--output_path_dir', required=True)\n"
                    "args = parser.parse_args()\n"
                    + ("raise AssertionError('observed value type mismatch')\n" if fail else "")
                    + f"(Path(args.output_path_dir) / 'result.csv').write_text('value\\n{value}\\n')\n"
                )

            failed_script = candidate(1, fail=True)
            revised_script = candidate(1)
            session = CandidateProbeSession(
                workspace_root=input_dir,
                probe_root=root / "probes" / "session",
                max_executions=2,
                timeout_sec=30,
            )
            artifacts = SDKProcessingArtifacts()

            async def confirm_query(_client, prompt, _artifacts):
                self.assertIn("candidate_execution_failed", prompt)
                self.assertIn("observed value type mismatch", prompt)
                payload = {
                    "summary": "removed the invalid type assertion",
                    "task_contract": {},
                    "task_formula_graph": None,
                    "final_script": revised_script,
                    "output_files": ["result.csv"],
                    "self_checks": [],
                    "assumptions": [],
                }
                return f"```json\n{json.dumps(payload)}\n```", None

            with patch(
                "tableflow.processing.agents.orchestrator._query_and_drain_with_provider_retry",
                side_effect=confirm_query,
            ) as confirmation_query:
                confirmed = asyncio.run(
                    _confirm_probed_final_script(
                        client=object(),
                        payload=SDKProcessingPayload(final_script=failed_script),
                        artifacts=artifacts,
                        session=session,
                        prompt_payload={},
                        graph_session=OperationGraphSession(
                            public_task="Copy the value.",
                            workbook_entities=[],
                        ),
                    )
                )

            confirmation_query.assert_called_once()
            self.assertEqual(confirmed.final_script, revised_script)
            self.assertTrue(confirmed.candidate_probe_validation["execution_verified"])
            self.assertEqual(len(session.executions), 2)
            self.assertEqual(
                session.executions[1]["base_candidate_id"],
                session.executions[0]["candidate_id"],
            )
            self.assertIn(
                "candidate_execution_failed",
                session.executions[1]["revision_reason"],
            )

    def test_exhausted_probe_atomically_submits_best_observed_candidate(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            input_dir = root / "workspace"
            input_dir.mkdir()
            (input_dir / "input.csv").write_text("value\n1\n", encoding="utf-8")

            def candidate(value: int, *, fail_after_write: bool = False) -> str:
                return (
                    "import argparse\n"
                    "from pathlib import Path\n"
                    "parser = argparse.ArgumentParser()\n"
                    "parser.add_argument('--input', required=True)\n"
                    "parser.add_argument('--output_path_dir', required=True)\n"
                    "args = parser.parse_args()\n"
                    f"(Path(args.output_path_dir) / 'result.csv').write_text('value\\n{value}\\n')\n"
                    + (
                        "raise AssertionError('candidate self-check failed')\n"
                        if fail_after_write
                        else ""
                    )
                )

            first_script = candidate(1, fail_after_write=True)
            verified_script = candidate(2)
            unexecuted_script = candidate(3)
            session = CandidateProbeSession(
                workspace_root=input_dir,
                probe_root=root / "probes" / "session",
                max_executions=2,
                timeout_sec=30,
            )
            first = session.execute(first_script)
            second = session.execute(
                verified_script,
                base_candidate_id=first["candidate_id"],
                revision_reason="The observed artifact showed that the requested value is 2.",
            )
            artifacts = SDKProcessingArtifacts()

            with patch(
                "tableflow.processing.agents.orchestrator._query_and_drain_with_provider_retry"
            ) as confirmation_query:
                confirmed = asyncio.run(
                    _confirm_probed_final_script(
                        client=object(),
                        payload=SDKProcessingPayload(final_script=unexecuted_script),
                        artifacts=artifacts,
                        session=session,
                        prompt_payload={},
                        graph_session=OperationGraphSession(
                            public_task="Write the observed value.",
                            workbook_entities=[],
                        ),
                    )
                )

            confirmation_query.assert_not_called()
            self.assertEqual(confirmed.final_script, verified_script)
            self.assertTrue(confirmed.candidate_probe_validation["execution_verified"])
            self.assertEqual(
                confirmed.candidate_probe_validation["matched_candidate_id"],
                second["candidate_id"],
            )
            self.assertIn(
                "atomically selected the best candidate supported by objective execution facts",
                artifacts.transcript[-1]["text"],
            )

    def test_generated_script_is_credential_free_and_path_bounded(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            attempt_dir = root / "attempt"
            input_dir = root / "input"
            output_dir = root / "output"
            secret_path = root / "private" / "secret.txt"
            attempt_dir.mkdir()
            input_dir.mkdir()
            secret_path.parent.mkdir()
            (input_dir / "public.txt").write_text("public", encoding="utf-8")
            secret_path.write_text("private", encoding="utf-8")
            script_path = attempt_dir / "solution.py"
            script_path.write_text(
                "import argparse\n"
                "import json\n"
                "import os\n"
                "import socket\n"
                "import subprocess\n"
                "from pathlib import Path\n"
                "parser = argparse.ArgumentParser()\n"
                "parser.add_argument('--input', required=True)\n"
                "parser.add_argument('--output_path_dir', required=True)\n"
                "args = parser.parse_args()\n"
                "checks = {}\n"
                "checks['input_read'] = (Path(args.input) / 'public.txt').read_text() == 'public'\n"
                "try:\n"
                "    (Path(args.input) / 'public.txt').write_text('mutated')\n"
                "    checks['input_write_blocked'] = False\n"
                "except PermissionError:\n"
                "    checks['input_write_blocked'] = True\n"
                f"secret = Path({str(secret_path)!r})\n"
                "try:\n"
                "    secret.read_text()\n"
                "    checks['private_read_blocked'] = False\n"
                "except PermissionError:\n"
                "    checks['private_read_blocked'] = True\n"
                "checks['secret_env_removed'] = os.getenv('DF_TEST_PRIVATE_KEY') is None\n"
                "try:\n"
                "    subprocess.run(['echo', 'unsafe'])\n"
                "    checks['subprocess_blocked'] = False\n"
                "except PermissionError:\n"
                "    checks['subprocess_blocked'] = True\n"
                "try:\n"
                "    socket.create_connection(('127.0.0.1', 9), timeout=0.01)\n"
                "    checks['network_blocked'] = False\n"
                "except PermissionError:\n"
                "    checks['network_blocked'] = True\n"
                "output = Path(args.output_path_dir)\n"
                "output.mkdir(parents=True, exist_ok=True)\n"
                "(output / 'sandbox.json').write_text(json.dumps(checks))\n",
                encoding="utf-8",
            )

            with patch.dict("os.environ", {"DF_TEST_PRIVATE_KEY": "must-not-leak"}):
                result = run_solution_script(
                    script_path=script_path,
                    input_dir=input_dir,
                    output_dir=output_dir,
                    timeout_sec=30,
                    sandbox_enabled=True,
                )

            self.assertTrue(result.ok, result.stderr)
            checks = json.loads((output_dir / "sandbox.json").read_text(encoding="utf-8"))
            self.assertTrue(all(checks.values()), checks)
            self.assertEqual((input_dir / "public.txt").read_text(encoding="utf-8"), "public")
            self.assertEqual(secret_path.read_text(encoding="utf-8"), "private")

    def test_normal_pandas_processing_still_runs_inside_boundary(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            attempt_dir = root / "attempt"
            input_dir = root / "input"
            output_dir = root / "output"
            attempt_dir.mkdir()
            input_dir.mkdir()
            (input_dir / "input.csv").write_text("value\n2\n3\n", encoding="utf-8")
            script_path = attempt_dir / "solution.py"
            script_path.write_text(
                "import argparse\n"
                "from pathlib import Path\n"
                "import pandas as pd\n"
                "parser = argparse.ArgumentParser()\n"
                "parser.add_argument('--input', required=True)\n"
                "parser.add_argument('--output_path_dir', required=True)\n"
                "args = parser.parse_args()\n"
                "frame = pd.read_csv(Path(args.input) / 'input.csv')\n"
                "frame['double'] = frame['value'] * 2\n"
                "frame.to_csv(Path(args.output_path_dir) / 'gt.csv', index=False)\n",
                encoding="utf-8",
            )
            result = run_solution_script(
                script_path=script_path,
                input_dir=input_dir,
                output_dir=output_dir,
                timeout_sec=30,
            )
            self.assertTrue(result.ok, result.stderr)
            self.assertEqual(
                (output_dir / "gt.csv").read_text(encoding="utf-8"),
                "value,double\n2,4\n3,6\n",
            )

    def test_failed_legacy_retry_does_not_replace_the_canonical_error(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            attempt_dir = root / "attempt"
            input_dir = root / "input"
            output_dir = root / "output"
            attempt_dir.mkdir()
            input_dir.mkdir()
            (input_dir / "input.csv").write_text("value\n1\n", encoding="utf-8")
            script_path = attempt_dir / "solution.py"
            script_path.write_text(
                "import argparse\n"
                "from pathlib import Path\n"
                "parser = argparse.ArgumentParser()\n"
                "parser.add_argument('--input', nargs='+', required=True)\n"
                "parser.add_argument('--output_path_dir', required=True)\n"
                "args = parser.parse_args()\n"
                "if Path(args.input[0]).is_dir():\n"
                "    raise RuntimeError('canonical-directory-error')\n"
                "raise RuntimeError('legacy-file-error')\n",
                encoding="utf-8",
            )

            result = run_solution_script(
                script_path=script_path,
                input_dir=input_dir,
                output_dir=output_dir,
                timeout_sec=30,
            )

            self.assertFalse(result.ok)
            self.assertIn("canonical-directory-error", result.stderr)
            self.assertNotIn("legacy-file-error", result.stderr)

    def test_legacy_file_list_compatibility_can_still_recover_a_candidate(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            attempt_dir = root / "attempt"
            input_dir = root / "input"
            output_dir = root / "output"
            attempt_dir.mkdir()
            input_dir.mkdir()
            (input_dir / "input.csv").write_text("value\n1\n", encoding="utf-8")
            script_path = attempt_dir / "solution.py"
            script_path.write_text(
                "import argparse\n"
                "from pathlib import Path\n"
                "parser = argparse.ArgumentParser()\n"
                "parser.add_argument('--input', nargs='+', required=True)\n"
                "parser.add_argument('--output_path_dir', required=True)\n"
                "args = parser.parse_args()\n"
                "content = Path(args.input[0]).read_text()\n"
                "output = Path(args.output_path_dir)\n"
                "output.mkdir(parents=True, exist_ok=True)\n"
                "(output / 'result.csv').write_text(content)\n",
                encoding="utf-8",
            )

            result = run_solution_script(
                script_path=script_path,
                input_dir=input_dir,
                output_dir=output_dir,
                timeout_sec=30,
            )

            self.assertTrue(result.ok, result.stderr)
            self.assertEqual(
                (output_dir / "result.csv").read_text(encoding="utf-8"),
                "value\n1\n",
            )

    def test_final_sandbox_executes_when_old_temp_directory_exceeds_windows_limit(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            target_attempt_length = 237
            segment_length = target_attempt_length - len(str(root)) - len("/attempt") - 1
            deep = root / ("x" * segment_length)
            attempt_dir = deep / "attempt"
            input_dir = root / "input"
            output_dir = attempt_dir / "output"
            attempt_dir.mkdir(parents=True)
            input_dir.mkdir()
            (input_dir / "input.csv").write_text("value\n1\n", encoding="utf-8")
            script_path = attempt_dir / "solution.py"
            script_path.write_text(
                "import argparse\n"
                "from pathlib import Path\n"
                "parser = argparse.ArgumentParser()\n"
                "parser.add_argument('--input', required=True)\n"
                "parser.add_argument('--output_path_dir', required=True)\n"
                "args = parser.parse_args()\n"
                "source = Path(args.input) / 'input.csv'\n"
                "target = Path(args.output_path_dir) / 'result.csv'\n"
                "target.write_bytes(source.read_bytes())\n",
                encoding="utf-8",
            )

            result = run_solution_script(
                script_path=script_path,
                input_dir=input_dir,
                output_dir=output_dir,
                timeout_sec=30,
            )

            self.assertGreaterEqual(len(str(attempt_dir / "sandbox_tmp")), 248)
            self.assertLess(len(str(attempt_dir / ".t")), 248)
            self.assertTrue(result.ok, result.stderr)
            self.assertTrue((output_dir / "result.csv").is_file())

    def test_normal_openpyxl_processing_still_runs_inside_boundary(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            attempt_dir = root / "attempt"
            input_dir = root / "input"
            output_dir = root / "output"
            attempt_dir.mkdir()
            input_dir.mkdir()
            workbook_path = input_dir / "input.xlsx"
            workbook = Workbook()
            workbook.active["A1"] = 5
            workbook.save(workbook_path)
            workbook.close()
            script_path = attempt_dir / "solution.py"
            script_path.write_text(
                "import argparse\n"
                "from pathlib import Path\n"
                "from openpyxl import load_workbook\n"
                "parser = argparse.ArgumentParser()\n"
                "parser.add_argument('--input', required=True)\n"
                "parser.add_argument('--output_path_dir', required=True)\n"
                "args = parser.parse_args()\n"
                "book = load_workbook(Path(args.input) / 'input.xlsx', data_only=False)\n"
                "book.active['B1'] = '=A1*2'\n"
                "book.save(Path(args.output_path_dir) / 'result.xlsx')\n"
                "book.close()\n",
                encoding="utf-8",
            )
            result = run_solution_script(
                script_path=script_path,
                input_dir=input_dir,
                output_dir=output_dir,
                timeout_sec=30,
            )
            self.assertTrue(result.ok, result.stderr)
            output = load_workbook(output_dir / "result.xlsx", data_only=False)
            try:
                self.assertEqual(output.active["A1"].value, 5)
                self.assertEqual(output.active["B1"].value, "=A1*2")
            finally:
                output.close()


if __name__ == "__main__":
    unittest.main()
