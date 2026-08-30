from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path
from zipfile import ZipFile

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font

from tableflow.processing.runtime.target_binding import TargetReference
from tableflow.processing.runtime.workbook_artifact_diff import (
    review_workbook_artifact_diff,
)


def _range_target() -> TargetReference:
    return TargetReference.model_validate(
        {
            "target_id": "model_b1",
            "kind": "range",
            "sheet": "Model",
            "range": "Model!B1",
            "state": "explicit",
            "evidence_source": "explicit_public_text",
            "public_quote": "Model!B1",
        }
    )


def _write_input(path: Path) -> None:
    workbook = Workbook()
    model = workbook.active
    model.title = "Model"
    model["A1"] = 5
    model["A1"].font = Font(bold=True)
    model["B1"] = "=A1*2"
    notes = workbook.create_sheet("Notes")
    notes["A1"] = "preserve me"
    notes.freeze_panes = "A2"
    workbook.save(path)
    workbook.close()


class SDKWorkbookArtifactDiffTests(unittest.TestCase):
    def test_bounded_change_preserves_everything_outside_target(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "input.xlsx"
            candidate = root / "candidate.xlsx"
            _write_input(source)
            shutil.copy2(source, candidate)
            workbook = load_workbook(candidate, data_only=False)
            workbook["Model"]["B1"] = "=A1*3"
            workbook.save(candidate)
            workbook.close()

            report = review_workbook_artifact_diff(
                public_input=source,
                candidate=candidate,
                targets=[_range_target()],
            )

        self.assertTrue(report.applicable)
        self.assertTrue(report.valid, report.hard_issues)
        self.assertGreater(report.checked_cell_count, 0)

    def test_outside_target_cell_change_is_observed_hard_failure(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "input.xlsx"
            candidate = root / "candidate.xlsx"
            _write_input(source)
            shutil.copy2(source, candidate)
            workbook = load_workbook(candidate, data_only=False)
            workbook["Model"]["A1"] = 99
            workbook.save(candidate)
            workbook.close()
            report = review_workbook_artifact_diff(
                public_input=source,
                candidate=candidate,
                targets=[_range_target()],
            )
        self.assertFalse(report.valid)
        issue = next(
            item for item in report.hard_issues if item["code"] == "outside_target_cells_changed"
        )
        self.assertEqual(issue["runtime_disposition"], "hard_block")
        self.assertEqual(issue["changed_cells"], ["Model!A1"])

    def test_sheet_loss_outside_target_is_hard_failure(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "input.xlsx"
            candidate = root / "candidate.xlsx"
            _write_input(source)
            workbook = load_workbook(source, data_only=False)
            workbook.remove(workbook["Notes"])
            workbook.save(candidate)
            workbook.close()
            report = review_workbook_artifact_diff(
                public_input=source,
                candidate=candidate,
                targets=[_range_target()],
            )
        self.assertFalse(report.valid)
        issue = next(
            item for item in report.hard_issues if item["code"] == "outside_target_sheet_set_changed"
        )
        self.assertEqual(issue["removed_sheets"], ["Notes"])

    def test_explicit_global_workbook_target_disables_outside_diff(self) -> None:
        target = TargetReference.model_validate(
            {
                "target_id": "whole_book",
                "kind": "file",
                "file": "input.xlsx",
                "state": "explicit",
                "evidence_source": "explicit_public_text",
                "public_quote": "entire workbook",
            }
        )
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "input.xlsx"
            candidate = root / "candidate.xlsx"
            _write_input(source)
            workbook = Workbook()
            workbook.save(candidate)
            workbook.close()
            report = review_workbook_artifact_diff(
                public_input=source,
                candidate=candidate,
                targets=[target],
            )
        self.assertFalse(report.applicable)
        self.assertTrue(report.valid)

    def test_bounded_edit_cannot_silently_drop_embedded_package_objects(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "input.xlsx"
            candidate = root / "candidate.xlsx"
            _write_input(source)
            shutil.copy2(source, candidate)
            with ZipFile(source, "a") as archive:
                archive.writestr("xl/embeddings/oleObject1.bin", b"embedded-object")
            report = review_workbook_artifact_diff(
                public_input=source,
                candidate=candidate,
                targets=[_range_target()],
            )
        issue = next(
            item
            for item in report.hard_issues
            if item["code"] == "outside_target_package_parts_changed"
        )
        self.assertEqual(issue["removed_parts"], ["xl/embeddings/oleObject1.bin"])


if __name__ == "__main__":
    unittest.main()
