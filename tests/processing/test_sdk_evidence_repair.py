from __future__ import annotations

import unittest
from types import SimpleNamespace

from tableflow.processing.agents.orchestrator import (
    _build_runtime_repair_prompt,
    _compact_repair_context_for_prompt,
    _compact_workspace_manifest,
)
from tableflow.processing.runtime.evidence_repair import (
    build_evidence_repair_context,
    collect_repair_failures,
)
from tableflow.processing.sandbox.python_runner import PythonExecutionResult


def _attempt(**overrides: object) -> SimpleNamespace:
    values: dict[str, object] = {
        "attempt_index": 1,
        "payload_summary": "candidate",
        "execution_result": {"ok": True, "stderr": ""},
        "hygiene_report": {
            "pre_execution_script_guard": {"valid": True, "issues": []},
            "issues": [
                {
                    "code": "legacy_regex_guess",
                    "severity": "shadow",
                    "runtime_disposition": "shadow",
                }
            ],
        },
        "finalizer_reports": [],
        "semantic_risk_report": {
            "blocking_issues": [
                {"code": "legacy_semantic_guess", "severity": "blocking"}
            ]
        },
        "workbook_evidence_report": {
            "blocking_issues": [
                {"code": "legacy_workbook_guess", "severity": "blocking"}
            ]
        },
        "plan_conformance_report": {"repair_issues": []},
        "operation_graph_validation": {"issues": []},
        "formula_validation_report": {"hard_issues": [], "repair_issues": []},
        "input_unchanged": True,
        "artifact_hashes": {"output.xlsx": "abc"},
        "accepted_for_runtime": False,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


class SDKEvidenceRepairTests(unittest.TestCase):
    def test_real_execution_result_contract_does_not_mark_success_as_failure(self) -> None:
        execution = PythonExecutionResult(
            returncode=0,
            stdout="done",
            stderr="",
            command=["python", "solution.py"],
            output_files=["output.xlsx"],
        )
        failures = collect_repair_failures(
            _attempt(execution_result=execution.to_dict())
        )
        self.assertTrue(execution.to_dict()["ok"])
        self.assertNotIn("execution_failed", {item["code"] for item in failures})

    def test_legacy_semantic_guesses_do_not_enter_repair(self) -> None:
        self.assertEqual(collect_repair_failures(_attempt()), [])

    def test_observed_and_typed_findings_enter_repair(self) -> None:
        attempt = _attempt(
            execution_result={"ok": False, "stderr": "NameError: value"},
            plan_conformance_report={
                "repair_issues": [
                    {
                        "code": "graph_step_not_lowered",
                        "message": "step missing",
                        "runtime_disposition": "repair",
                    }
                ]
            },
            formula_validation_report={
                "hard_issues": [],
                "repair_issues": [
                    {
                        "code": "formula_expression_not_lowered",
                        "message": "missing operator",
                        "runtime_disposition": "repair",
                        "missing_operators": ["/"],
                    }
                ],
            },
        )

        failures = collect_repair_failures(attempt)

        self.assertEqual(
            [item["code"] for item in failures],
            [
                "execution_failed",
                "graph_step_not_lowered",
                "formula_expression_not_lowered",
            ],
        )
        self.assertEqual(failures[0]["source"], "execution_fact")
        self.assertEqual(failures[2]["evidence"]["missing_operators"], ["/"])

    def test_context_and_prompt_have_no_lesson_or_heuristic_channel(self) -> None:
        attempt = _attempt(
            operation_graph_validation={
                "issues": [
                    {
                        "code": "operation_node_ungrounded",
                        "message": "quote required",
                    }
                ]
            }
        )
        context = build_evidence_repair_context(
            attempt,
            task_objective="Update Model!C1.",
            workspace_manifest=[
                {"workspace_path": "workspace/input.xlsx", "sha256": "123"}
            ],
            workbook_task_contract={},
            data_profiling={"schema_version": "profile.v1"},
            previous_code="print('candidate')",
            locate_failure=lambda _code, _error: {},
        )
        context["repair_memory_preview"] = {"lesson": "must not pass through"}
        context["semantic_risk_review"] = {"guess": "must not pass through"}

        compact = _compact_repair_context_for_prompt(context)
        prompt = _build_runtime_repair_prompt(context)

        self.assertEqual(
            compact["authorized_failures"][0]["code"],
            "operation_node_ungrounded",
        )
        self.assertNotIn("repair_memory_preview", compact)
        self.assertNotIn("semantic_risk_review", compact)
        self.assertNotIn("must not pass through", prompt)
        self.assertIn("operation_node_ungrounded", prompt)
        self.assertIn("typed operation graph", prompt)
        self.assertNotIn("artifact_hashes", compact["previous_candidate"])

    def test_model_workspace_manifest_omits_internal_hashes(self) -> None:
        compact = _compact_workspace_manifest(
            [
                {
                    "input_index": 1,
                    "local_name": "input.xlsx",
                    "suffix": ".xlsx",
                    "sha256": "0123456789abcdef" * 4,
                }
            ]
        )

        self.assertEqual(
            compact,
            [
                {
                    "input_index": 1,
                    "local_name": "input.xlsx",
                    "suffix": ".xlsx",
                }
            ],
        )


if __name__ == "__main__":
    unittest.main()
