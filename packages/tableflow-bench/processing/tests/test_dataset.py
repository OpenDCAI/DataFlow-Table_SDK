from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from openpyxl import Workbook
import yaml

from tableflow_bench.processing.contracts import CATEGORIES, render_public_prompt
from tableflow_bench.processing.dataset import (
    DatasetError,
    inspect_dataset,
    load_cases,
    stage_public_workspace,
)


def make_workbook(path: Path, value: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    workbook = Workbook()
    workbook.active["A1"] = value
    workbook.save(path)


def make_dataset(root: Path) -> Path:
    config_root = root.parent / "SWE-agent" / "config"
    config_root.mkdir(parents=True)
    for name, objective in (
        ("spreadsheet.yaml", ""),
        ("visualisation.yaml", "## Visualization objective\n"),
    ):
        (config_root / name).write_text(
            yaml.safe_dump(
                {
                    "agent": {
                        "templates": {
                            "instance_template": (
                                objective
                                + "**Instruction:** {{instruction}}\n"
                                + "**Input File:** {{spreadsheet_path}}\n"
                                + "**Output Path:** {{output_path}}"
                            )
                        }
                    }
                },
                sort_keys=False,
            ),
            encoding="utf-8",
        )
    for category in CATEGORIES:
        category_root = root / category
        public_path = "spreadsheet/case_group/Inconsistent Color Coding_input.xlsx"
        make_workbook(category_root / public_path, "public")
        make_workbook(category_root / "gold" / "gold.xlsx", "oracle")
        row = {
            "id": f"{category}-001",
            "instruction": "Complete the requested calculation.",
            "spreadsheet_path": public_path,
            "golden_response_path": "gold/gold.xlsx",
        }
        if category == "Visualization":
            row["criteria"] = [{"description": "A chart exists"}]
        else:
            row["answer_position"] = "Sheet!A1"
        (category_root / "dataset.json").write_text(
            json.dumps([row]),
            encoding="utf-8",
        )
    return root


class DatasetTests(unittest.TestCase):
    def test_load_validate_and_stage_public_material_only(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = make_dataset(Path(temporary) / "data")
            cases = load_cases(root)
            report = inspect_dataset(root)
            self.assertEqual(len(cases), 4)
            self.assertEqual(report["total"], 4)

            repository_root = root.parent
            self.assertEqual(len(load_cases(repository_root)), 4)
            self.assertEqual(inspect_dataset(repository_root)["data_root"], str(root))

            case = cases[0]
            workspace = stage_public_workspace(case, Path(temporary) / case.opaque_id)
            files = sorted(
                path.relative_to(workspace.root).as_posix()
                for path in workspace.root.rglob("*")
                if path.is_file()
            )
            expected_input = "input/Inconsistent Color Coding_input.xlsx"
            self.assertEqual(files, [expected_input])
            prompt = render_public_prompt(case)
            self.assertIn(case.instruction, prompt)
            self.assertNotIn(str(case.oracle.gold_path), prompt)
            self.assertNotIn(case.oracle.answer_position or "never", prompt)
            self.assertNotIn(case.source_id, prompt)
            self.assertIn(f"**Input File:** {expected_input}", prompt)
            expected_output = "output/output.xlsx"
            self.assertEqual(
                workspace.output_path.relative_to(workspace.root).as_posix(),
                expected_output,
            )
            self.assertIn(f"**Output Path:** {expected_output}", prompt)

            visual_prompt = render_public_prompt(cases[-1])
            self.assertIn("## Visualization objective", visual_prompt)
            self.assertNotIn("## Visualization objective", prompt)

    def test_dataset_path_escape_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = make_dataset(Path(temporary) / "data")
            manifest = root / "Debugging" / "dataset.json"
            rows = json.loads(manifest.read_text(encoding="utf-8"))
            rows[0]["spreadsheet_path"] = "../Template/input/input.xlsx"
            manifest.write_text(json.dumps(rows), encoding="utf-8")
            with self.assertRaisesRegex(DatasetError, "escapes"):
                load_cases(root)


if __name__ == "__main__":
    unittest.main()
