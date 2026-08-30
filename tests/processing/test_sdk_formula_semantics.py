from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from openpyxl import Workbook

from tableflow.processing.runtime.formula_semantics import (
    FormulaBindingGraph,
    FormulaBinding,
    TaskFormulaGraph,
    UnitBinding,
    build_workbook_formula_graph,
    validate_formula_bindings,
)
from tableflow.processing.runtime.target_binding import TargetReference


class SDKFormulaSemanticsTests(unittest.TestCase):
    def test_complex_expression_remains_unknown_when_static_order_is_not_proven(self) -> None:
        task = "Calculate daily accrual in Model!C1 as balance times rate divided by 90."
        task_graph = TaskFormulaGraph.model_validate(
            {
                "requirements": [
                    {
                        "metric_id": "accrual",
                        "target_id": "accrual_target",
                        "public_quote": "Calculate daily accrual in Model!C1 as balance times rate divided by 90",
                        "expression": {
                            "kind": "binary",
                            "operator": "/",
                            "children": [
                                {
                                    "kind": "binary",
                                    "operator": "*",
                                    "children": [
                                        {"kind": "reference", "reference": "balance"},
                                        {"kind": "reference", "reference": "rate"},
                                    ],
                                },
                                {"kind": "literal", "value": 90},
                            ],
                        },
                        "source_bindings": {
                            "balance": ["Model!A1"],
                            "rate": ["Model!B1"],
                        },
                    }
                ]
            }
        )
        target = TargetReference.model_validate(
            {
                "target_id": "accrual_target",
                "kind": "range",
                "sheet": "Model",
                "range": "Model!C1",
                "state": "explicit",
                "evidence_source": "explicit_public_text",
                "public_quote": "Model!C1",
            }
        )
        bindings = FormulaBindingGraph(
            bindings=[FormulaBinding(metric_id="accrual", target=target, state="explicit")]
        )
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "candidate.xlsx"
            workbook = Workbook()
            sheet = workbook.active
            sheet.title = "Model"
            sheet["C1"] = "=A1*B1/90"
            workbook.save(path)
            workbook.close()
            candidate = build_workbook_formula_graph(path)

        report = validate_formula_bindings(
            public_task=task,
            task_graph=task_graph,
            binding_graph=bindings,
            candidate_graph=candidate,
        )
        self.assertEqual(report.repair_issues, [])
        self.assertEqual(report.verified_formula_cells, [])
        self.assertEqual(report.unknown_formula_cells, ["'Model'!C1"])

    def test_non_commutative_operand_order_is_not_falsely_verified(self) -> None:
        task = "Calculate variance in Model!C1 as actual minus budget."
        task_graph = TaskFormulaGraph.model_validate(
            {
                "requirements": [
                    {
                        "metric_id": "variance",
                        "target_id": "variance_target",
                        "public_quote": "Calculate variance in Model!C1 as actual minus budget",
                        "expression": {
                            "kind": "binary",
                            "operator": "-",
                            "children": [
                                {"kind": "reference", "reference": "actual"},
                                {"kind": "reference", "reference": "budget"},
                            ],
                        },
                        "source_bindings": {
                            "actual": ["Model!A1"],
                            "budget": ["Model!B1"],
                        },
                    }
                ]
            }
        )
        target = TargetReference.model_validate(
            {
                "target_id": "variance_target",
                "kind": "range",
                "sheet": "Model",
                "range": "Model!C1",
                "state": "explicit",
                "evidence_source": "explicit_public_text",
                "public_quote": "Model!C1",
            }
        )
        bindings = FormulaBindingGraph(
            bindings=[FormulaBinding(metric_id="variance", target=target, state="explicit")]
        )
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "candidate.xlsx"
            workbook = Workbook()
            sheet = workbook.active
            sheet.title = "Model"
            sheet["C1"] = "=B1-A1"
            workbook.save(path)
            workbook.close()
            candidate = build_workbook_formula_graph(path)

        report = validate_formula_bindings(
            public_task=task,
            task_graph=task_graph,
            binding_graph=bindings,
            candidate_graph=candidate,
        )
        self.assertEqual(report.verified_formula_cells, [])
        self.assertIn(
            "formula_expression_structure_mismatch",
            {item["code"] for item in report.repair_issues},
        )

    def test_workbook_graph_extracts_dependencies_and_relative_shape(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "model.xlsx"
            workbook = Workbook()
            sheet = workbook.active
            sheet.title = "Model"
            sheet["A1"] = 2
            sheet["B1"] = "=A1*2"
            sheet["C1"] = "=B1+1"
            workbook.save(path)
            workbook.close()
            graph = build_workbook_formula_graph(path)

        self.assertEqual(len(graph.formula_cells), 2)
        self.assertIn(("'Model'!C1", "'Model'!B1"), graph.dependency_edges)
        self.assertEqual(graph.circular_components, [])
        self.assertEqual(graph.recalculation_status, "not_attempted_no_excel_engine")

    def test_formula_cycle_is_visible_but_not_automatically_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "cycle.xlsx"
            workbook = Workbook()
            sheet = workbook.active
            sheet.title = "Model"
            sheet["A1"] = "=B1"
            sheet["B1"] = "=A1"
            workbook.save(path)
            workbook.close()
            graph = build_workbook_formula_graph(path)
        self.assertEqual(graph.circular_components, [["'Model'!A1", "'Model'!B1"]])

    def test_whole_column_reference_is_bounded_instead_of_materialized(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "large-reference.xlsx"
            workbook = Workbook()
            sheet = workbook.active
            sheet.title = "Model"
            sheet["B1"] = "=SUM(A:A)"
            workbook.save(path)
            workbook.close()
            graph = build_workbook_formula_graph(path)
        self.assertEqual(graph.formula_cells[0].references, [])
        self.assertEqual(graph.formula_cells[0].unresolved_references, ["A:A"])
        self.assertEqual(graph.sheet_dimensions, {"Model": "B1:B1"})

    def test_unit_scale_must_be_positive(self) -> None:
        with self.assertRaises(ValueError):
            UnitBinding(scale=0)

    def test_explicit_formula_target_missing_is_observed_hard_failure(self) -> None:
        task = "Fill formulas in Model!B1:B2."
        task_graph = TaskFormulaGraph.model_validate(
            {
                "requirements": [
                    {
                        "metric_id": "metric",
                        "target_id": "target",
                        "public_quote": "Fill formulas in Model!B1:B2",
                        "expression": {"kind": "unresolved", "unresolved_reason": "model must bind source"},
                    }
                ]
            }
        )
        target = TargetReference.model_validate(
            {
                "target_id": "target",
                "kind": "range",
                "sheet": "Model",
                "range": "Model!B1:B2",
                "state": "explicit",
                "public_quote": "Model!B1:B2",
            }
        )
        bindings = FormulaBindingGraph(
            bindings=[FormulaBinding(metric_id="metric", target=target, state="explicit")]
        )
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "candidate.xlsx"
            workbook = Workbook()
            workbook.active.title = "Model"
            workbook.active["B1"] = "=1+1"
            workbook.save(path)
            workbook.close()
            candidate = build_workbook_formula_graph(path)
        report = validate_formula_bindings(
            public_task=task,
            task_graph=task_graph,
            binding_graph=bindings,
            candidate_graph=candidate,
        )
        self.assertFalse(report.valid)
        self.assertEqual([item["cell"] for item in report.hard_issues], ["'Model'!B2"])

    def test_unavailable_recalculation_is_unknown_not_failure(self) -> None:
        task_graph = TaskFormulaGraph()
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "candidate.xlsx"
            workbook = Workbook()
            workbook.save(path)
            workbook.close()
            candidate = build_workbook_formula_graph(path)
        report = validate_formula_bindings(
            public_task="No formula requirement.",
            task_graph=task_graph,
            binding_graph=FormulaBindingGraph(),
            candidate_graph=candidate,
        )
        self.assertTrue(report.valid)
        self.assertEqual(report.hard_issues, [])
        self.assertEqual(report.recalculation_status, "not_attempted_no_excel_engine")

    def test_grounded_expression_is_checked_against_candidate_formula(self) -> None:
        task = "Calculate margin in Model!C1 as revenue divided by cost."
        task_graph = TaskFormulaGraph.model_validate(
            {
                "requirements": [
                    {
                        "metric_id": "margin",
                        "target_id": "margin_target",
                        "public_quote": "Calculate margin in Model!C1 as revenue divided by cost",
                        "expression": {
                            "kind": "binary",
                            "operator": "/",
                            "children": [
                                {"kind": "reference", "reference": "revenue"},
                                {"kind": "reference", "reference": "cost"},
                            ],
                        },
                        "source_bindings": {
                            "revenue": ["Model!A1"],
                            "cost": ["Model!B1"],
                        },
                    }
                ]
            }
        )
        target = TargetReference.model_validate(
            {
                "target_id": "margin_target",
                "kind": "range",
                "sheet": "Model",
                "range": "Model!C1",
                "state": "explicit",
                "public_quote": "Model!C1",
            }
        )
        bindings = FormulaBindingGraph(
            bindings=[FormulaBinding(metric_id="margin", target=target, state="explicit")]
        )
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "candidate.xlsx"
            workbook = Workbook()
            sheet = workbook.active
            sheet.title = "Model"
            sheet["A1"] = 100
            sheet["B1"] = 80
            sheet["C1"] = "=A1/B1"
            workbook.save(path)
            workbook.close()
            candidate = build_workbook_formula_graph(path)

        report = validate_formula_bindings(
            public_task=task,
            task_graph=task_graph,
            binding_graph=bindings,
            candidate_graph=candidate,
        )
        self.assertTrue(report.valid)
        self.assertEqual(report.repair_issues, [])
        self.assertEqual(report.verified_formula_cells, ["'Model'!C1"])

    def test_period_vector_bindings_align_each_target_formula_by_position(self) -> None:
        task = "Calculate forecast margin in Model!G3:J3."
        task_graph = TaskFormulaGraph.model_validate(
            {
                "requirements": [
                    {
                        "metric_id": "margin",
                        "target_id": "forecast_margin",
                        "public_quote": "Calculate forecast margin in Model!G3:J3",
                        "expression": {
                            "kind": "binary",
                            "operator": "/",
                            "children": [
                                {"kind": "reference", "reference": "revenue"},
                                {"kind": "reference", "reference": "cost"},
                            ],
                        },
                        "source_bindings": {
                            "revenue": ["Model!G1:J1"],
                            "cost": ["Model!G2:J2"],
                        },
                    }
                ]
            }
        )
        target = TargetReference.model_validate(
            {
                "target_id": "forecast_margin",
                "kind": "range",
                "sheet": "Model",
                "range": "Model!G3:J3",
                "state": "explicit",
                "public_quote": "Model!G3:J3",
            }
        )
        bindings = FormulaBindingGraph(
            bindings=[FormulaBinding(metric_id="margin", target=target, state="explicit")]
        )
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "candidate.xlsx"
            workbook = Workbook()
            sheet = workbook.active
            sheet.title = "Model"
            for column in "GHIJ":
                sheet[f"{column}3"] = f"={column}1/{column}2"
            workbook.save(path)
            workbook.close()
            candidate = build_workbook_formula_graph(path)

        report = validate_formula_bindings(
            public_task=task,
            task_graph=task_graph,
            binding_graph=bindings,
            candidate_graph=candidate,
        )
        self.assertEqual(report.repair_issues, [])
        self.assertEqual(
            report.verified_formula_cells,
            ["'Model'!G3", "'Model'!H3", "'Model'!I3", "'Model'!J3"],
        )

    def test_expression_mismatch_requests_repair_without_claiming_excel_truth(self) -> None:
        task = "Calculate margin in Model!C1 as revenue divided by cost."
        task_graph = TaskFormulaGraph.model_validate(
            {
                "requirements": [
                    {
                        "metric_id": "margin",
                        "target_id": "margin_target",
                        "public_quote": "Calculate margin in Model!C1 as revenue divided by cost",
                        "expression": {
                            "kind": "binary",
                            "operator": "/",
                            "children": [
                                {"kind": "reference", "reference": "revenue"},
                                {"kind": "reference", "reference": "cost"},
                            ],
                        },
                        "source_bindings": {
                            "revenue": ["Model!A1"],
                            "cost": ["Model!B1"],
                        },
                    }
                ]
            }
        )
        target = TargetReference.model_validate(
            {
                "target_id": "margin_target",
                "kind": "range",
                "sheet": "Model",
                "range": "Model!C1",
                "state": "explicit",
                "public_quote": "Model!C1",
            }
        )
        bindings = FormulaBindingGraph(
            bindings=[FormulaBinding(metric_id="margin", target=target, state="explicit")]
        )
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "candidate.xlsx"
            workbook = Workbook()
            sheet = workbook.active
            sheet.title = "Model"
            sheet["A1"] = 100
            sheet["B1"] = 80
            sheet["C1"] = "=A1"
            workbook.save(path)
            workbook.close()
            candidate = build_workbook_formula_graph(path)

        report = validate_formula_bindings(
            public_task=task,
            task_graph=task_graph,
            binding_graph=bindings,
            candidate_graph=candidate,
        )
        self.assertTrue(report.valid)
        issue = next(
            item for item in report.repair_issues if item["code"] == "formula_expression_not_lowered"
        )
        self.assertEqual(issue["runtime_disposition"], "repair")
        self.assertEqual(issue["missing_references"], ["'Model'!B1"])
        self.assertEqual(issue["missing_operators"], ["/"])

    def test_unmatched_unit_quote_requests_repair_not_artifact_rejection(self) -> None:
        task_graph = TaskFormulaGraph.model_validate(
            {
                "requirements": [
                    {
                        "metric_id": "revenue",
                        "target_id": "target",
                        "public_quote": "Copy revenue into Model!B1",
                        "expression": {"kind": "reference", "reference": "revenue"},
                        "source_bindings": {"revenue": ["Model!A1"]},
                        "unit": {"label": "millions", "scale": 1000000, "public_quote": "$ millions"},
                    }
                ]
            }
        )
        target = TargetReference.model_validate(
            {
                "target_id": "target",
                "kind": "range",
                "sheet": "Model",
                "range": "Model!B1",
                "state": "explicit",
                "public_quote": "Model!B1",
            }
        )
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "candidate.xlsx"
            workbook = Workbook()
            workbook.active.title = "Model"
            workbook.active["A1"] = 10
            workbook.active["B1"] = "=A1"
            workbook.save(path)
            workbook.close()
            candidate = build_workbook_formula_graph(path)
        report = validate_formula_bindings(
            public_task="Copy revenue into Model!B1.",
            task_graph=task_graph,
            binding_graph=FormulaBindingGraph(
                bindings=[FormulaBinding(metric_id="revenue", target=target, state="explicit")]
            ),
            candidate_graph=candidate,
        )
        self.assertTrue(report.valid)
        self.assertIn(
            "formula_unit_quote_not_found",
            {item["code"] for item in report.repair_issues},
        )


if __name__ == "__main__":
    unittest.main()
