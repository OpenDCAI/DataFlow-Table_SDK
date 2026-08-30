from __future__ import annotations

import json
import unittest

from tableflow.processing.agents.orchestrator import (
    _attach_validated_operation_graph,
    _collect_public_entities,
    _try_parse_payload_with_report,
)
from tableflow.processing.runtime.models import SDKProcessingPayload
from tableflow.processing.runtime.operation_graph import (
    OperationGraph,
    OperationGraphSession,
    validate_operation_graph,
)


class SDKOperationGraphTests(unittest.TestCase):
    def test_exact_quote_and_schema_binding_authorize_targets(self) -> None:
        task = "Update the Revenue formulas in Model!C10:C20 and preserve all other cells."
        graph = OperationGraph.model_validate(
            {
                "nodes": [
                    {
                        "node_id": "fill_revenue",
                        "action": "formula_completion",
                        "public_quote": "Update the Revenue formulas in Model!C10:C20",
                        "targets": [
                            {
                                "target_id": "revenue_range",
                                "kind": "range",
                                "sheet": "Model",
                                "range": "Model!C10:C20",
                                "state": "explicit",
                                "public_quote": "Model!C10:C20",
                                "evidence_source": "explicit_public_text",
                            }
                        ],
                    }
                ]
            }
        )
        validation = validate_operation_graph(graph, public_task=task)
        self.assertTrue(validation.structurally_valid)
        self.assertTrue(validation.grounded)
        self.assertEqual(validation.confirmed_target_ids, ["revenue_range"])
        self.assertEqual(
            validation.graph.nodes[0].targets[0].evidence_source.value,
            "explicit_public_text",
        )

    def test_profile_collections_provide_literal_schema_entities(self) -> None:
        entities = _collect_public_entities(
            {
                "workspace_manifest": [{"local_name": "input.xlsx"}],
                "data_profiling": {
                    "inputs": [
                        {
                            "sheets": [
                                {
                                    "sheet": "Model",
                                    "range": "A1:C20",
                                    "columns": ["Revenue", "Cost", "Margin"],
                                }
                            ]
                        }
                    ]
                },
            }
        )
        self.assertIn("input.xlsx", entities)
        self.assertIn("Model", entities)
        self.assertIn("Model!A1:C20", entities)
        self.assertIn("Margin", entities)

        graph = OperationGraph.model_validate(
            {
                "nodes": [
                    {
                        "node_id": "update_model",
                        "action": "custom",
                        "unresolved": ["formula semantics remain model-owned"],
                        "targets": [
                            {
                                "target_id": "model_range",
                                "kind": "range",
                                "sheet": "Model",
                                "range": "A1:C20",
                                "state": "confirmed",
                                "schema_entity": "Model!A1:C20",
                            }
                        ],
                    }
                ]
            }
        )
        validation = validate_operation_graph(
            graph,
            public_task="Update the supplied workbook.",
            workbook_entities=entities,
        )
        self.assertEqual(validation.confirmed_target_ids, [])
        self.assertEqual(validation.candidate_target_ids, ["model_range"])
        self.assertFalse(validation.graph.nodes[0].targets[0].authorizes_write_scope)
        self.assertEqual(
            validation.graph.nodes[0].targets[0].evidence_source.value,
            "workbook_schema",
        )

    def test_unseen_wording_does_not_require_a_classifier_label(self) -> None:
        task = "Give each record a quality indicator derived from its measured score."
        graph = OperationGraph.model_validate(
            {
                "nodes": [
                    {
                        "node_id": "n1",
                        "action": "custom",
                        "description": "Derive the requested indicator.",
                        "public_quote": "Give each record a quality indicator",
                    }
                ]
            }
        )
        validation = validate_operation_graph(graph, public_task=task)
        self.assertTrue(validation.structurally_valid)
        self.assertTrue(validation.grounded)

    def test_bad_explicit_binding_is_downgraded_not_promoted(self) -> None:
        graph = OperationGraph.model_validate(
            {
                "nodes": [
                    {
                        "node_id": "n1",
                        "action": "write",
                        "public_quote": "Update the table",
                        "targets": [
                            {
                                "target_id": "invented",
                                "name": "NeverNamedTarget",
                                "state": "explicit",
                                "public_quote": "NeverNamedTarget",
                            }
                        ],
                    }
                ]
            }
        )
        validation = validate_operation_graph(graph, public_task="Update the table")
        self.assertTrue(validation.structurally_valid)
        self.assertFalse(validation.grounded)
        self.assertEqual(validation.candidate_target_ids, ["invented"])
        self.assertEqual(validation.graph.nodes[0].targets[0].state.value, "candidate")

    def test_dependency_cycle_is_structural_failure_but_not_semantic_guess(self) -> None:
        graph = OperationGraph.model_validate(
            {
                "nodes": [
                    {"node_id": "a", "action": "custom", "unresolved": ["meaning"], "depends_on": ["b"]},
                    {"node_id": "b", "action": "custom", "unresolved": ["meaning"], "depends_on": ["a"]},
                ]
            }
        )
        validation = validate_operation_graph(graph, public_task="Do the requested update")
        self.assertFalse(validation.structurally_valid)
        self.assertIn("operation_dependency_cycle", {issue.code for issue in validation.issues})

    def test_session_retains_validated_submission_for_payload_bridge(self) -> None:
        session = OperationGraphSession(public_task="Create a summary table.")
        validation = session.submit(
            {
                "nodes": [
                    {
                        "node_id": "summary",
                        "action": "aggregate",
                        "public_quote": "Create a summary table",
                    }
                ]
            }
        )
        self.assertIs(session.validation, validation)
        self.assertEqual(session.graph.nodes[0].node_id, "summary")
        self.assertEqual(len(session.submissions), 1)

    def test_session_observations_ground_an_inspected_subrange(self) -> None:
        session = OperationGraphSession(public_task="Complete the model.")
        session.observe_entities(["input.xlsx", "Model", "Model!A1:J40"])
        validation = session.submit(
            {
                "nodes": [
                    {
                        "node_id": "fill_forecast",
                        "action": "write_formulas",
                        "public_quote": "Complete the model",
                        "targets": [
                            {
                                "target_id": "forecast",
                                "kind": "range",
                                "file": "input.xlsx",
                                "sheet": "Model",
                                "range": "G14:J14",
                                "state": "confirmed",
                                "evidence_source": "workbook_schema",
                                "schema_entity": "Model forecast row 14",
                            }
                        ],
                    }
                ]
            }
        )
        self.assertTrue(validation.grounded)
        self.assertEqual(validation.confirmed_target_ids, [])
        self.assertEqual(validation.candidate_target_ids, ["forecast"])
        report: dict[str, object] = {}
        attached = _attach_validated_operation_graph(
            SDKProcessingPayload(final_script="print('done')"),
            prompt_payload={
                "task_objective": "Complete the model.",
                "workspace_manifest": [],
                "data_profiling": {},
            },
            parse_report=report,
            graph_session=session,
        )
        self.assertTrue(report["operation_graph_grounded"])
        self.assertEqual(
            attached.operation_graph.nodes[0].targets[0].state.value,
            "confirmed",
        )

    def test_unrelated_public_quote_cannot_self_authorize_model_target(self) -> None:
        graph = OperationGraph.model_validate(
            {
                "nodes": [
                    {
                        "node_id": "sort",
                        "action": "sort",
                        "public_quote": "Create a sorted Product list",
                        "targets": [
                            {
                                "target_id": "invented_range",
                                "kind": "range",
                                "sheet": "Sheet1",
                                "range": "A1:G19",
                                "state": "explicit",
                                "public_quote": "Create a sorted Product list",
                            }
                        ],
                    }
                ]
            }
        )
        validation = validate_operation_graph(
            graph,
            public_task="Create a sorted Product list on a new sheet.",
            workbook_entities=["Sheet1", "Sheet1!A1:G19"],
        )
        self.assertFalse(validation.grounded)
        self.assertEqual(validation.confirmed_target_ids, [])
        self.assertEqual(validation.candidate_target_ids, ["invented_range"])
        self.assertIn(
            "explicit_target_quote_does_not_name_target",
            {issue.code for issue in validation.issues},
        )

    def test_final_payload_parser_accepts_typed_graphs(self) -> None:
        raw = {
            "summary": "updated",
            "operation_graph": {
                "nodes": [
                    {
                        "node_id": "summary",
                        "action": "aggregate",
                        "public_quote": "Create a summary table",
                    }
                ]
            },
            "task_formula_graph": None,
            "final_script": (
                "import argparse\n"
                "from pathlib import Path\n"
                "parser = argparse.ArgumentParser()\n"
                "parser.add_argument('--output_path_dir')\n"
                "args = parser.parse_args()\n"
                "Path(args.output_path_dir, 'gt.csv').write_text('value\\n1\\n')\n"
            ),
            "output_files": ["gt.csv"],
        }
        payload, report = _try_parse_payload_with_report(
            "```json\n" + json.dumps(raw) + "\n```"
        )
        self.assertIsNotNone(payload)
        self.assertEqual(payload.operation_graph.nodes[0].node_id, "summary")
        self.assertEqual(report["candidate_count"], 1)

    def test_payload_parser_accepts_formula_period_and_unit_shorthand(self) -> None:
        raw = {
            "summary": "updated",
            "task_formula_graph": {
                "requirements": [
                    {
                        "metric_id": "revenue",
                        "target_id": "forecast",
                        "public_quote": "Complete the model",
                        "expression": {"kind": "reference", "reference": "Revenue"},
                        "period": "quarterly",
                        "unit": "$ millions",
                    }
                ]
            },
            "final_script": (
                "import argparse\n"
                "from pathlib import Path\n"
                "parser = argparse.ArgumentParser()\n"
                "parser.add_argument('--input')\n"
                "parser.add_argument('--output_path_dir')\n"
                "args = parser.parse_args()\n"
                "Path(args.output_path_dir, 'output.xlsx').write_text('ok')\n"
            ),
            "output_files": ["output.xlsx"],
        }
        payload, report = _try_parse_payload_with_report(
            "```json\n" + json.dumps(raw) + "\n```"
        )
        self.assertIsNotNone(payload)
        requirement = payload.task_formula_graph.requirements[0]
        self.assertEqual(requirement.period.label, "quarterly")
        self.assertEqual(requirement.unit.label, "$ millions")
        self.assertEqual(report["rejected_candidates"], [])

    def test_payload_parser_unwraps_literal_final_script_python_fence(self) -> None:
        script = (
            "\nimport argparse\n"
            "from pathlib import Path\n"
            "from openpyxl import Workbook\n"
            "parser = argparse.ArgumentParser()\n"
            "parser.add_argument('--input')\n"
            "parser.add_argument('--output_path_dir')\n"
            "args = parser.parse_args()\n"
            "book = Workbook()\n"
            "book.save(Path(args.output_path_dir, 'output.xlsx'))\n"
            "print(\"\\\\n\")\n"
        )
        response = (
            "The executed candidate is final.\n\n"
            "```python\nfinal_script = \"\"\""
            + script
            + "\"\"\"\n```"
        )

        payload, report = _try_parse_payload_with_report(response)

        self.assertIsNotNone(payload)
        self.assertEqual(payload.final_script, script)
        self.assertEqual(report["selected_source"], "fenced_python")
        self.assertTrue(
            report["candidates"][0]["final_script_assignment_unwrapped"]
        )

    def test_mcp_submission_bridges_into_payload_when_final_json_omits_graph(self) -> None:
        session = OperationGraphSession(public_task="Create a summary table.")
        session.submit(
            {
                "nodes": [
                    {
                        "node_id": "summary",
                        "action": "aggregate",
                        "public_quote": "Create a summary table",
                    }
                ]
            }
        )
        payload = SDKProcessingPayload(final_script="print('done')")
        report: dict[str, object] = {}
        attached = _attach_validated_operation_graph(
            payload,
            prompt_payload={
                "task_objective": "Create a summary table.",
                "workspace_manifest": [],
                "data_profiling": {},
            },
            parse_report=report,
            graph_session=session,
        )
        self.assertEqual(attached.operation_plan_source, "model_grounded_operation_graph")
        self.assertEqual(attached.operation_plan[0]["operation"], "aggregate")
        self.assertTrue(report["operation_graph_grounded"])


if __name__ == "__main__":
    unittest.main()
