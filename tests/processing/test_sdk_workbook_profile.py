from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pandas as pd
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.worksheet.formula import ArrayFormula

from tableflow.processing.agents.orchestrator import (
    _collect_harness_write_hints,
    _compact_data_profile,
)
from tableflow.processing.runtime.workbook_public_profile import profile_workbook
from tableflow.processing.runtime.workbook_public_profile import _serialized_bytes
from tableflow.processing.tools.processing_tools import (
    _bounded_frame_preview,
    safe_workbook_formula_cells,
    safe_workbook_sheet_preview,
    safe_workbook_summary,
)


class SDKWorkbookProfileTests(unittest.TestCase):
    def test_r5_2_profile_locators_are_collected_with_advisory_provenance(self) -> None:
        hints = _collect_harness_write_hints(
            {
                "inputs": [
                    {
                        "schema_version": "dataflow.sdk_public_workbook_profile.v2",
                        "sheets": [
                            {
                                "sheet": "Forecast",
                                "candidate_target_regions": [
                                    {
                                        "range": "D13:F13",
                                        "confidence": "medium",
                                        "evidence": ["highlighted_blank"],
                                    }
                                ],
                                "task_label_anchors": [
                                    {
                                        "cell": "B20",
                                        "label": "Revenue",
                                        "candidate_write_ranges": ["C20:F20"],
                                        "evidence": ["exact_public_task_phrase"],
                                    }
                                ],
                            }
                        ],
                    }
                ]
            }
        )

        self.assertEqual(
            [(item["sheet"], item["range"]) for item in hints],
            [("Forecast", "D13:F13"), ("Forecast", "C20:F20")],
        )
        self.assertTrue(
            all(
                item["authority"] == "advisory_search_hint_not_task_semantics"
                for item in hints
            )
        )

    def test_default_v2_workbook_profile_survives_prompt_compaction(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "input.xlsx"
            workbook = Workbook()
            workbook.active.title = "Forecast"
            workbook.active["A1"] = "Revenue"
            workbook.save(path)
            workbook.close()

            profile = profile_workbook(
                path,
                task_objective="Complete the Forecast sheet.",
            )
            profile["input_index"] = 1
            profile["input_name"] = "input1"
            compact = _compact_data_profile(
                {
                    "schema_version": "dataflow.sdk_public_data_profile.v2",
                    "inputs": [profile],
                    "cross_table_relationships": [],
                }
            )

        workbook_profile = compact["inputs"][0]["workbook_profile"]
        self.assertEqual(
            workbook_profile["schema_version"],
            "dataflow.sdk_public_workbook_profile.v2",
        )
        self.assertEqual(workbook_profile["active_sheet"], "Forecast")
        self.assertEqual(workbook_profile["sheet_catalog"][0]["sheet"], "Forecast")
        self.assertEqual(workbook_profile["sheets"][0]["sheet"], "Forecast")

    def test_prompt_profile_exposes_target_candidates_only_as_search_hints(self) -> None:
        raw_profile = {
            "schema_version": "dataflow.sdk_public_data_profile.v2",
            "inputs": [
                {
                    "path": "input.xlsx",
                    "input_name": "input1",
                    "schema_version": "dataflow.sdk_public_workbook_profile.v2",
                    "workbook_type": ".xlsx",
                    "sheet_count": 1,
                    "active_sheet": "Forecast",
                    "sheet_catalog": [{"sheet": "Forecast"}],
                    "sheets": [
                        {
                            "sheet": "Forecast",
                            "candidate_target_regions": [
                                {"range": "C10:E10", "confidence": "medium"}
                            ],
                            "task_label_anchors": [
                                {
                                    "cell": "A10",
                                    "label": "Revenue",
                                    "evidence": [
                                        "exact_public_task_phrase",
                                        "candidate_write_range_from_public_style_band",
                                    ],
                                    "candidate_write_ranges": ["C10:E10"],
                                }
                            ],
                        }
                    ],
                    "target_candidate_policy": {
                        "status": "hypotheses_only",
                        "requirement": "verify before writing",
                    },
                    "profile_policy": {"candidate_regions_are_binding": False},
                }
            ],
            "cross_table_relationships": [],
        }

        compact = _compact_data_profile(raw_profile)
        public = compact["inputs"][0]["workbook_profile"]
        sheet = public["sheets"][0]
        anchor = sheet["task_label_anchors"][0]

        self.assertNotIn("target_candidate_policy", public)
        self.assertEqual(public["search_hint_policy"]["authority"], "advisory")
        self.assertFalse(public["profile_policy"]["search_hints_are_binding"])
        self.assertNotIn("candidate_target_regions", sheet)
        self.assertEqual(
            sheet["search_regions"][0]["purpose"],
            "inspection_hint_not_write_permission",
        )
        self.assertNotIn("candidate_write_ranges", anchor)
        self.assertEqual(anchor["search_ranges"], ["C10:E10"])
        self.assertEqual(anchor["search_range_authority"], "advisory")
        self.assertIn(
            "search_range_from_public_style_band",
            anchor["evidence"],
        )
        self.assertIn(
            "candidate_write_ranges",
            raw_profile["inputs"][0]["sheets"][0]["task_label_anchors"][0],
        )

    def test_small_workbook_sheet_preview_is_complete_and_explicit(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "input.xlsx"
            workbook = Workbook()
            sheet = workbook.active
            for row in range(1, 38):
                for column in range(1, 15):
                    sheet.cell(row=row, column=column, value=f"r{row}c{column}")
            workbook.save(path)
            workbook.close()

            preview = safe_workbook_sheet_preview(
                path,
                sheet.title,
                rows=37,
                cols=14,
            )

        self.assertEqual(preview["returned_range"], "A1:N37")
        self.assertEqual(len(preview["preview"]), 37)
        self.assertTrue(all(len(row) == 14 for row in preview["preview"]))
        self.assertEqual(preview["preview"][-1][-1], "r37c14")
        self.assertEqual(preview["window"]["returned_cell_count"], 518)
        self.assertFalse(preview["window"]["truncated"])

    def test_large_workbook_preview_is_cell_bounded_and_pageable(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "input.xlsx"
            workbook = Workbook()
            sheet = workbook.active
            sheet.cell(row=100, column=50, value="extent")
            workbook.save(path)
            workbook.close()

            preview = safe_workbook_sheet_preview(
                path,
                sheet.title,
                rows=100,
                cols=50,
            )

        window = preview["window"]
        self.assertEqual(preview["returned_range"], "A1:AN30")
        self.assertEqual(window["returned_cell_count"], 1_200)
        self.assertTrue(window["request_clamped_by_safety_budget"])
        self.assertTrue(window["truncated"])
        self.assertEqual(window["next_start_row"], 31)
        self.assertEqual(window["next_start_column"], 41)

    def test_workbook_preview_serializes_array_formula_as_formula_text(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "input.xlsx"
            workbook = Workbook()
            sheet = workbook.active
            sheet["C24"] = ArrayFormula(ref="C24", text="=C14")
            workbook.save(path)
            workbook.close()

            preview = safe_workbook_sheet_preview(
                path,
                sheet.title,
                rows=1,
                cols=1,
                start_row=24,
                start_col=3,
            )

        self.assertEqual(preview["preview"], [["=C14"]])
        self.assertNotIn("ArrayFormula object", str(preview))

    def test_sheet_preview_exposes_sparse_style_facts_only_when_requested(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "input.xlsx"
            workbook = Workbook()
            sheet = workbook.active
            sheet["A1"] = 10
            sheet["A1"].font = Font(color="0000FF")
            sheet["B1"] = "='Source'!A1"
            sheet["B1"].font = Font(color="00B050")
            workbook.create_sheet("Source")["A1"] = 10
            workbook.save(path)
            workbook.close()

            plain = safe_workbook_sheet_preview(path, "Sheet", rows=2, cols=2)
            styled = safe_workbook_sheet_preview(
                path,
                "Sheet",
                rows=2,
                cols=2,
                include_cell_facts=True,
            )

        self.assertNotIn("cell_facts", plain)
        facts = {item["cell"]: item for item in styled["cell_facts"]}
        self.assertEqual(facts["A1"]["content_kind"], "number")
        self.assertEqual(facts["A1"]["font_color"], "rgb:000000FF")
        self.assertEqual(facts["B1"]["content_kind"], "cross_sheet_formula")
        self.assertEqual(facts["B1"]["formula"], "='Source'!A1")
        self.assertEqual(facts["B1"]["font_color"], "rgb:0000B050")

    def test_compact_catalog_retains_style_backed_formula_frontier(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "input.xlsx"
            workbook = Workbook()
            workbook.remove(workbook.active)
            for index in range(1, 13):
                sheet = workbook.create_sheet(f"Schedule {index:02d}")
                sheet["A3"] = 2024
                for coordinate, formula in (
                    ("B3", "=A3+1"),
                    ("C3", "=B3+1"),
                    ("D3", "=C3+1"),
                ):
                    sheet[coordinate] = formula
                    sheet[coordinate].number_format = "0"
                sheet["E3"].number_format = "0"
                sheet["E10"] = "=1"
            workbook.save(path)
            workbook.close()

            profile = profile_workbook(
                path,
                task_objective="Complete the Schedule 01 workbook model.",
                max_tokens=2400,
            )

        catalog = {item["sheet"]: item for item in profile["sheet_catalog"]}
        frontier = catalog["Schedule 12"]["formula_frontier"]
        self.assertEqual(frontier["target_column"], "E")
        self.assertEqual(frontier["candidate_cells"], ["E3"])
        self.assertEqual(
            frontier["example"]["translated_formula"],
            "=D3+1",
        )
        self.assertTrue(profile["profile_budget"]["hard_cap_satisfied"])
        self.assertLessEqual(
            profile["profile_budget"]["serialized_utf8_bytes"],
            7200,
        )

    def test_large_workbook_tools_share_streaming_reader_and_formula_cursor(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "input.xlsx"
            workbook = Workbook()
            sheet = workbook.active
            sheet.title = "Model"
            sheet["A1"] = "Revenue"
            sheet["B2"] = "=A1"
            sheet["D4"] = "=B2"
            workbook.save(path)
            workbook.close()

            with patch(
                "tableflow.processing.tools.processing_tools.is_large_workbook_package",
                return_value=True,
            ):
                summary = safe_workbook_summary(path)
                preview = safe_workbook_sheet_preview(
                    path,
                    "Model",
                    rows=4,
                    cols=4,
                )
                first_page = safe_workbook_formula_cells(
                    path,
                    "Model",
                    limit=1,
                )
                second_page = safe_workbook_formula_cells(
                    path,
                    "Model",
                    limit=1,
                    start_row=first_page["next_start_row"],
                    start_col=first_page["next_start_column"],
                )

        self.assertEqual(summary["reader"], "streaming_ooxml")
        self.assertEqual(summary["sheets"][0]["max_row"], 4)
        self.assertEqual(summary["sheets"][0]["max_column"], 4)
        self.assertEqual(preview["reader"], "streaming_ooxml")
        self.assertEqual(preview["returned_range"], "A1:D4")
        self.assertEqual(preview["preview"][1][1], "=A1")
        self.assertEqual(first_page["formula_cells"], [{"cell": "B2", "formula": "=A1"}])
        self.assertTrue(first_page["truncated"])
        self.assertEqual(first_page["next_start_row"], 4)
        self.assertEqual(first_page["next_start_column"], 4)
        self.assertEqual(second_page["formula_cells"], [{"cell": "D4", "formula": "=B2"}])
        self.assertFalse(second_page["truncated"])

    def test_tabular_preview_can_return_a_complete_small_frame(self) -> None:
        frame = pd.DataFrame(
            [[f"r{row}c{column}" for column in range(14)] for row in range(37)],
            columns=[f"c{column}" for column in range(14)],
        )

        preview = _bounded_frame_preview(frame, rows=37)

        self.assertEqual(len(preview["preview"]), 37)
        self.assertEqual(len(preview["columns"]), 14)
        self.assertEqual(preview["window"]["returned_cell_count"], 518)
        self.assertFalse(preview["window"]["truncated"])

    def test_profile_v2_prioritizes_publicly_named_sheet_and_keeps_catalog(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "input.xlsx"
            workbook = Workbook()
            workbook.active.title = "Cover"
            for index in range(1, 40):
                sheet = workbook.create_sheet(f"Schedule {index:02d}")
                sheet["A1"] = "Metric"
                sheet["B1"] = "=1"
            workbook.save(path)
            workbook.close()

            with patch.dict(
                os.environ,
                {"DF_PROCESSING_SDK_WORKBOOK_PROFILE_V2": "1"},
            ):
                profile = profile_workbook(
                    path,
                    task_objective="Complete the Schedule 39 sheet.",
                    max_tokens=6000,
                )

            detailed = {sheet["sheet"] for sheet in profile["sheets"]}
            catalog = {sheet["sheet"] for sheet in profile["sheet_catalog"]}
            self.assertIn("Schedule 39", detailed)
            self.assertEqual(len(catalog), 40)
            self.assertEqual(profile["task_mentioned_sheets"], ["Schedule 39"])
            self.assertLessEqual(
                profile["profile_budget"]["serialized_utf8_bytes"],
                18_000,
            )
            self.assertTrue(profile["profile_budget"]["hard_cap_satisfied"])
            self.assertEqual(
                profile["profile_budget"]["serialized_utf8_bytes"],
                _serialized_bytes(profile),
            )

    def test_profile_v1_contract_remains_available_for_explicit_legacy_eval(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "input.xlsx"
            workbook = Workbook()
            workbook.save(path)
            workbook.close()

            with patch.dict(
                os.environ,
                {
                    "DF_PROCESSING_SDK_WORKBOOK_PROFILE_V2": "0",
                    "DF_PROCESSING_SDK_WORKBOOK_SEMANTIC_ENGINE_V1": "0",
                },
            ):
                profile = profile_workbook(path, max_tokens=6000)

            self.assertEqual(
                profile["schema_version"],
                "dataflow.sdk_public_workbook_profile.v1",
            )
            self.assertNotIn("sheet_catalog", profile)
            self.assertEqual(profile["profile_budget"]["max_tokens"], 6000)

    def test_profile_v2_is_the_sdk_default(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "input.xlsx"
            workbook = Workbook()
            workbook.save(path)
            workbook.close()

            with patch.dict(os.environ, {}, clear=True):
                profile = profile_workbook(path, max_tokens=6000)

            self.assertEqual(
                profile["schema_version"],
                "dataflow.sdk_public_workbook_profile.v2",
            )
            self.assertIn("sheet_catalog", profile)

    def test_profile_v2_formula_gaps_do_not_bridge_literal_or_unstyled_cells(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "input.xlsx"
            workbook = Workbook()
            sheet = workbook.active
            fill = PatternFill("solid", fgColor="FFFF00")
            for coordinate in ("J1", "N1", "R1", "V1"):
                sheet[coordinate].fill = fill
                sheet[coordinate] = f"={coordinate[0]}2"
            sheet["Q1"] = 2017
            workbook.save(path)
            workbook.close()

            with patch.dict(
                os.environ,
                {"DF_PROCESSING_SDK_WORKBOOK_PROFILE_V2": "1"},
            ):
                profile = profile_workbook(path, max_tokens=6000)

            gaps = {
                coordinate
                for item in profile["sheets"]
                for pattern in item.get("adjacent_formula_patterns") or []
                for coordinate in pattern.get("gap_cells") or []
            }
            self.assertNotIn("O1", gaps)
            self.assertNotIn("P1", gaps)

    def test_profile_v2_does_not_parse_tool_or_sheet_names_as_a1_cells(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "input.xlsx"
            workbook = Workbook()
            sheet = workbook.active
            sheet.title = "Model"
            sheet["C22"] = 1
            workbook.save(path)
            workbook.close()

            objective = (
                "Use python3 only if needed and inspect Sheet1, then update "
                "the explicit range 'Model'!C22:D24."
            )
            with patch.dict(
                os.environ,
                {"DF_PROCESSING_SDK_WORKBOOK_PROFILE_V2": "1"},
            ):
                profile = profile_workbook(
                    path,
                    task_objective=objective,
                    max_tokens=6000,
                )

            candidates = {
                item["range"]
                for sheet_profile in profile["sheets"]
                for item in sheet_profile.get("candidate_target_regions") or []
                if "task_text_range" in (item.get("evidence") or [])
            }
            self.assertIn("C22:D24", candidates)
            self.assertNotIn("HON3", candidates)
            self.assertNotIn("EET1", candidates)

    def test_profile_v2_exposes_only_publicly_named_label_anchors(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "input.xlsx"
            workbook = Workbook()
            sheet = workbook.active
            sheet.title = "Forecast"
            sheet["A10"] = "EBITDA Margin"
            sheet["A11"] = "Unrelated Internal Metric"
            sheet["A12"] = "Working Capital % Revenue"
            workbook.save(path)
            workbook.close()

            with patch.dict(
                os.environ,
                {"DF_PROCESSING_SDK_WORKBOOK_PROFILE_V2": "1"},
            ):
                profile = profile_workbook(
                    path,
                    task_objective=(
                        "In the Forecast sheet, calculate EBITDA Margin and "
                        "Working Capital as a percentage of Revenue."
                    ),
                    max_tokens=6000,
                )

            anchors = {
                item["cell"]: item["label"]
                for item in profile["sheets"][0].get("task_label_anchors") or []
            }
            self.assertEqual(anchors["A10"], "EBITDA Margin")
            self.assertEqual(anchors["A12"], "Working Capital % Revenue")
            self.assertNotIn("A11", anchors)

    def test_profile_v2_binds_task_metric_to_styled_blank_row_hypotheses(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "input.xlsx"
            workbook = Workbook()
            sheet = workbook.active
            sheet.title = "Forecast"
            sheet["A2"] = "Historical"
            sheet["A10"] = "EBITDA Margin %"
            for index, column in enumerate(("B", "C", "D", "E", "G", "H"), start=2021):
                sheet[f"{column}4"] = index
            for coordinate in ("B10", "C10", "D10", "E10", "G10", "H10"):
                sheet[coordinate].number_format = "0.0%"
            sheet["A12"] = "Sales Days"
            sheet["B12"] = "=B13/B14*365"
            sheet["B12"].number_format = "0.0"
            for coordinate in ("C12", "D12", "E12"):
                sheet[coordinate].number_format = "0.0"
            workbook.save(path)
            workbook.close()

            with patch.dict(
                os.environ,
                {
                    "DF_PROCESSING_SDK_WORKBOOK_PROFILE_V2": "1",
                    "DF_PROCESSING_SDK_WORKBOOK_TARGET_HYPOTHESES_V1": "1",
                },
            ):
                profile = profile_workbook(
                    path,
                    task_objective=(
                        "In the Forecast sheet, calculate EBITDA Margin for all historical "
                        "and forecast periods, then link Sales Days for forecast periods."
                    ),
                    max_tokens=6000,
                )

            anchors = {
                item["cell"]: item
                for item in profile["sheets"][0].get("task_label_anchors") or []
            }
            self.assertEqual(
                anchors["A10"]["candidate_write_ranges"],
                ["B10:E10", "G10:H10"],
            )
            self.assertEqual(anchors["A12"]["candidate_write_ranges"], ["C12:E12"])
            self.assertEqual(anchors["A12"]["adjacent_formula_seeds"], ["B12"])
            self.assertNotIn("candidate_write_ranges", anchors["A2"])

    def test_single_word_metric_uses_structure_instead_of_a_word_count_gate(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "input.xlsx"
            workbook = Workbook()
            sheet = workbook.active
            sheet.title = "Summary"
            sheet["A1"] = "Metric"
            sheet["B1"] = 2025
            sheet["C1"] = 2026
            sheet["A4"] = "Total"
            sheet["B4"].number_format = "0.00"
            sheet["C4"].number_format = "0.00"
            workbook.save(path)
            workbook.close()

            profile = profile_workbook(
                path,
                task_objective="In the Summary sheet, calculate Total for every period.",
                max_tokens=6000,
            )

        anchors = {
            item["label"]: item
            for item in profile["sheets"][0].get("task_label_anchors") or []
        }
        self.assertEqual(anchors["Total"]["candidate_write_ranges"], ["B4:C4"])

    def test_profile_v2_scopes_labels_to_their_public_sheet_clause(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "input.xlsx"
            workbook = Workbook()
            profit = workbook.active
            profit.title = "Profit & Loss"
            dcf = workbook.create_sheet("DCF")
            for sheet in (profit, dcf):
                sheet["A1"] = "Period"
                sheet["B1"] = 2025
                sheet["A5"] = "EBITDA Margin"
                sheet["B5"].number_format = "0.0%"
            dcf["A8"] = "Terminal Growth Rate"
            dcf["B8"].number_format = "0.0%"
            dcf["A9"] = "Sensitivity Analysis"
            workbook.save(path)
            workbook.close()

            with patch.dict(
                os.environ,
                {
                    "DF_PROCESSING_SDK_WORKBOOK_PROFILE_V2": "1",
                    "DF_PROCESSING_SDK_WORKBOOK_TARGET_HYPOTHESES_V1": "1",
                },
            ):
                profile = profile_workbook(
                    path,
                    task_objective=(
                        "In the Profit & Loss sheet, calculate EBITDA Margin. "
                        "In the DCF sheet, create a Sensitivity Analysis using the "
                        "pre-defined Terminal Growth Rate."
                    ),
                    max_tokens=6000,
                )

            sheets = {item["sheet"]: item for item in profile["sheets"]}
            dcf_anchors = {
                item["label"]: item
                for item in sheets["DCF"].get("task_label_anchors") or []
            }
            self.assertNotIn("EBITDA Margin", dcf_anchors)
            self.assertIn("Sensitivity Analysis", dcf_anchors)
            self.assertIn("public_task_source_parameter", dcf_anchors["Terminal Growth Rate"]["evidence"])
            self.assertNotIn("candidate_write_ranges", dcf_anchors["Terminal Growth Rate"])


if __name__ == "__main__":
    unittest.main()
