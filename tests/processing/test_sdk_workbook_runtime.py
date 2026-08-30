from __future__ import annotations

import copy
import hashlib
import os
import re
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from openpyxl import Workbook, load_workbook
from openpyxl.formula.tokenizer import TokenizerError

from tableflow.processing.config import ProcessingClaudeSDKConfig, normalize_public_finalizer_mode
from tableflow.processing.agents.orchestrator import SDKProcessingArtifacts
from tableflow.processing.runtime.config import SDKProcessingConfig
from tableflow.processing.runtime.ooxml_preflight import stage_public_input
from tableflow.processing.runtime.script_output_guard import data_only_workbook_save_issues
from tableflow.processing.runtime.plan_guard import _downgrade_workbook_static_coverage
from tableflow.processing.runtime.standalone_runner import (
    AttemptResult,
    StandaloneRunResult,
    _copy_inputs,
    _output_artifact_contract_report,
    _permanent_provider_error_attempt,
    _public_feedback_from_reports,
    _runtime_accepts,
    _remaining_task_sdk_config,
    _sdk_config,
    _semantic_blocker_signature,
    _transient_provider_error_attempt,
)
from tableflow.processing.sandbox.python_runner import PythonExecutionResult
from tableflow.system.stages import processing_output_folder
from tableflow.processing.runtime.workbook_mutation_evidence import (
    _defined_name_signatures,
    _task_requests_new_sheet_only,
)
from tableflow.processing.runtime.workbook_evidence import _semantic_transaction_check


class SDKWorkbookRuntimeTests(unittest.TestCase):
    def test_unreadable_workbook_is_rejected_by_the_shared_artifact_contract(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            (output / "broken.xlsx").write_bytes(b"not an OOXML package")
            execution = PythonExecutionResult(0, "", "", ["python"], [str(output / "broken.xlsx")])

            report = _output_artifact_contract_report(
                execution=execution,
                output_dir=output,
                modality="xlsx",
            )

            self.assertEqual(report["status"], "fail")
            self.assertEqual(report["code"], "unreadable_output_artifact")
            self.assertFalse(
                _runtime_accepts(execution, output, modality="xlsx")
            )

    def test_zero_byte_csv_is_not_runtime_success(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            (output / "result.csv").write_bytes(b"")
            execution = PythonExecutionResult(0, "", "", ["python"], [str(output / "result.csv")])

            report = _output_artifact_contract_report(
                execution=execution,
                output_dir=output,
                modality="csv",
                required_names=("result.csv",),
            )

            self.assertEqual(report["status"], "fail")
            self.assertFalse(report["output_readable"])

    def test_readable_workbook_passes_the_same_contract_used_for_selection(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            path = output / "result.xlsx"
            workbook = Workbook()
            workbook.save(path)
            workbook.close()
            execution = PythonExecutionResult(0, "", "", ["python"], [str(path)])

            report = _output_artifact_contract_report(
                execution=execution,
                output_dir=output,
                modality="workbook",
            )

            self.assertEqual(report["status"], "passed")
            self.assertTrue(report["output_readable"])
            self.assertTrue(report["modality_matches"])
            self.assertEqual(report["accepted_artifacts"], [str(path.resolve())])

    def test_selected_output_is_an_explicit_cross_stage_contract(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "candidates" / "attempt_2"
            output.mkdir(parents=True)
            artifact = output / "result.xlsx"
            workbook = Workbook()
            workbook.save(artifact)
            workbook.close()
            result = StandaloneRunResult(
                task_id="task",
                run_dir=str(Path(temporary) / "run"),
                attempts=[],
                success=True,
                selected_attempt=2,
                sdk_usage={},
                transcript_path="",
                selected_output_dir=str(output),
                selected_artifacts=[str(artifact)],
            )

            payload = result.to_dict()

            self.assertEqual(payload["selected_artifacts"], [str(artifact)])
            self.assertEqual(processing_output_folder(payload), output)

    def test_public_config_propagates_budget_and_runtime_controls(self) -> None:
        public = ProcessingClaudeSDKConfig(
            api_key="test",
            max_budget_usd=3.5,
            task_budget_tokens=12345,
            stable_python_sandbox=False,
            workspace_copy_limit_mb=7,
            best_of_n=2,
            candidate_temperature_diversity=0.25,
            dual_candidate_mode="auto",
            dual_candidate_abstain_repair_seed=True,
        )
        internal = _sdk_config(public)
        self.assertEqual(internal.max_budget_usd, 3.5)
        self.assertEqual(internal.task_budget_tokens, 12345)
        self.assertFalse(internal.stable_python_sandbox)
        self.assertEqual(internal.workspace_copy_limit_mb, 7)
        self.assertFalse(internal.legacy_shadow_diagnostics)
        self.assertEqual(internal.best_of_n, 2)
        self.assertEqual(internal.candidate_temperature_diversity, 0.25)
        self.assertEqual(internal.dual_candidate_mode, "auto")
        self.assertTrue(internal.dual_candidate_abstain_repair_seed)

    def test_each_repair_session_receives_only_the_remaining_task_budget(self) -> None:
        base = SDKProcessingConfig(
            model_name="test-model",
            max_budget_usd=10.0,
            task_budget_tokens=1000,
        )
        spent = SDKProcessingArtifacts(
            usage={
                "input_tokens": 100,
                "cache_creation_input_tokens": 50,
                "cache_read_input_tokens": 25,
                "output_tokens": 25,
            },
            total_cost_usd=2.5,
            num_turns=3,
            transcript=[
                {
                    "candidate_probe_usage": {
                        "executions": 1,
                        "max_executions": 1,
                    }
                }
            ],
        )

        remaining = _remaining_task_sdk_config(base, spent)

        self.assertEqual(remaining.max_budget_usd, 7.5)
        self.assertEqual(remaining.task_budget_tokens, 800)
        self.assertEqual(remaining.max_turns, base.max_turns - 3)
        self.assertEqual(remaining.candidate_probe_max_executions, 0)

    def test_missing_cost_accounting_cannot_open_another_dollar_bounded_session(self) -> None:
        base = SDKProcessingConfig(model_name="test-model", max_budget_usd=10.0)
        spent = SDKProcessingArtifacts(
            usage={"input_tokens": 10, "output_tokens": 2},
            total_cost_usd=0.0,
        )

        with self.assertRaisesRegex(RuntimeError, "accounting unavailable"):
            _remaining_task_sdk_config(base, spent)

    def test_permanent_provider_failure_is_not_transient(self) -> None:
        attempt = AttemptResult(
            attempt_index=1,
            payload_summary="Provider/runtime error: 401 Unauthorized; insufficient quota",
            script_path="",
            hygiene_report={},
            execution_result={"returncode": 1, "stderr": "quota exhausted"},
        )
        self.assertTrue(_permanent_provider_error_attempt(attempt))
        self.assertFalse(_transient_provider_error_attempt(attempt))

    def test_transient_provider_timeout_remains_bounded_retryable(self) -> None:
        attempt = AttemptResult(
            attempt_index=1,
            payload_summary="Provider query timed out",
            script_path="",
            hygiene_report={},
            execution_result={"returncode": 124, "stderr": "timeout"},
        )
        self.assertFalse(_permanent_provider_error_attempt(attempt))
        self.assertTrue(_transient_provider_error_attempt(attempt))

    def test_repeated_staging_replaces_old_inputs_instead_of_duplicating_them(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "input.csv"
            workspace = root / "w"
            source.write_text("value\nold\n", encoding="utf-8")
            first = _copy_inputs([source], workspace)
            source.write_text("value\nnew\n", encoding="utf-8")
            second = _copy_inputs([source], workspace)

            self.assertEqual([path.name for path in workspace.iterdir()], ["input.csv"])
            self.assertEqual(
                Path(second[0]["workspace_path"]).read_text(encoding="utf-8"),
                "value\nnew\n",
            )
            self.assertNotEqual(first[0]["source_sha256"], second[0]["source_sha256"])
            self.assertEqual(second[0]["source_sha256"], second[0]["staged_sha256"])

    def test_product_staging_preserves_legitimate_template_and_solution_sheets(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source.xlsx"
            workspace = root / "w"
            workbook = Workbook()
            workbook.active.title = "Template"
            workbook["Template"]["A1"] = "customer template"
            workbook.create_sheet("Solution")["A1"] = "business solution"
            workbook.save(source)
            workbook.close()

            manifest = _copy_inputs([source], workspace)

            staged = load_workbook(Path(manifest[0]["workspace_path"]), data_only=False)
            try:
                self.assertEqual(staged["Template"]["A1"].value, "customer template")
                self.assertEqual(staged["Solution"]["A1"].value, "business solution")
            finally:
                staged.close()
            self.assertFalse(manifest[0]["sheet_role_policy"]["applied"])

    def test_sheet_role_isolation_remains_explicit_opt_in_policy(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source.xlsx"
            workspace = root / "w"
            workbook = Workbook()
            workbook.active.title = "Solution"
            workbook["Solution"]["A1"] = "hidden only when caller opts in"
            workbook.save(source)
            workbook.close()

            manifest = _copy_inputs(
                [source],
                workspace,
                isolate_sheet_roles=True,
            )

            staged = load_workbook(Path(manifest[0]["workspace_path"]), data_only=False)
            try:
                self.assertIsNone(staged["Solution"]["A1"].value)
            finally:
                staged.close()
            self.assertTrue(manifest[0]["sheet_role_policy"]["applied"])

    def test_full_sheet_rewrite_requires_typed_authorized_target(self) -> None:
        script = """
from openpyxl import load_workbook
wb = load_workbook('input.xlsx', data_only=False)
ws = wb['Model']
ws.delete_rows(1, ws.max_row)
ws['A1'] = 'rebuilt'
wb.save('output.xlsx')
"""
        blocked = data_only_workbook_save_issues(script)
        allowed = data_only_workbook_save_issues(
            script,
            authorized_write_targets=[
                {
                    "target_id": "model_sheet",
                    "kind": "sheet",
                    "sheet": "Model",
                    "state": "explicit",
                    "public_quote": "replace the entire Model sheet",
                }
            ],
        )
        self.assertIn(
            "existing_worksheet_full_clear_before_rewrite",
            {item["code"] for item in blocked},
        )
        self.assertNotIn(
            "existing_worksheet_full_clear_before_rewrite",
            {item["code"] for item in allowed},
        )

    def test_ooxml_preflight_repairs_only_staged_core_namespace(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            valid = root / "valid.xlsx"
            malformed = root / "malformed.xlsx"
            staged = root / "staged.xlsx"
            workbook = Workbook()
            workbook.save(valid)
            workbook.close()
            _remove_core_namespace(valid, malformed, "dcterms")
            source_hash = _sha256(malformed)

            report = stage_public_input(malformed, staged)

            self.assertEqual(_sha256(malformed), source_hash)
            self.assertTrue(report["core_properties_repaired"])
            self.assertIn("dcterms", report["root_namespaces_added"])
            loaded = load_workbook(staged, read_only=True, data_only=False)
            loaded.close()

    def test_ooxml_preflight_keeps_valid_package_byte_identical(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source.xlsx"
            staged = root / "staged.xlsx"
            workbook = Workbook()
            workbook.save(source)
            workbook.close()

            report = stage_public_input(source, staged)

            self.assertFalse(report["core_properties_repaired"])
            self.assertEqual(_sha256(source), _sha256(staged))

    def test_workbook_guard_v2_downgrades_only_static_coverage(self) -> None:
        issues = [
            {"code": "script_missing_critical_ir_operator", "severity": "blocking"},
            {"code": "model_plan_missing_critical_operator", "severity": "blocking"},
            {"code": "optimizer_script_syntax_error", "severity": "blocking"},
        ]
        with patch.dict(os.environ, {"DF_PROCESSING_SDK_WORKBOOK_GUARD_V2": "1"}):
            remaining, advisories = _downgrade_workbook_static_coverage(
                issues=issues,
                advisories=[],
                tabular_ir={"modality": "workbook"},
            )
        self.assertEqual(
            [item["code"] for item in remaining],
            ["model_plan_missing_critical_operator", "optimizer_script_syntax_error"],
        )
        self.assertEqual(
            [item["code"] for item in advisories],
            ["script_missing_critical_ir_operator"],
        )
        self.assertEqual(advisories[0]["runtime_disposition"], "execute_then_validate_workbook")

    def test_optional_repeated_blocker_guard_is_disabled_by_default(self) -> None:
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("DF_PROCESSING_SDK_MAX_REPEATED_SEMANTIC_BLOCKERS", None)
            config = SDKProcessingConfig.from_state(
                {"request": {"model": "test-model"}}
            )

        self.assertEqual(SDKProcessingConfig(model_name="test-model").max_repeated_semantic_blockers, 0)
        self.assertEqual(config.max_repeated_semantic_blockers, 0)

    def test_production_cannot_enable_legacy_semantic_finalizers(self) -> None:
        self.assertEqual(normalize_public_finalizer_mode(None), "contract_only")
        self.assertEqual(normalize_public_finalizer_mode("off"), "off")
        with self.assertRaises(ValueError):
            normalize_public_finalizer_mode("legacy")

    def test_unavailable_semantic_verifier_is_not_an_agent_failure(self) -> None:
        check = _semantic_transaction_check(
            {
                "applicable": False,
                "commit_reason": "ambiguous_public_input_candidate_pair",
                "warnings": [{"code": "verifier_not_applicable"}],
            }
        )

        self.assertFalse(check["applies"])
        self.assertTrue(check["valid"])
        self.assertEqual(check["blocking_issues"], [])

    def test_new_sheet_scope_uses_shared_negation_aware_intent(self) -> None:
        self.assertTrue(
            _task_requests_new_sheet_only(
                "Put the summary on a separate worksheet."
            )
        )
        self.assertFalse(
            _task_requests_new_sheet_only(
                "Update the values without creating a new worksheet."
            )
        )

    def test_runtime_v2_retains_unparseable_defined_name_as_evidence(self) -> None:
        class BrokenDefinition:
            attr_text = "bad()"
            localSheetId = None
            hidden = False

            @property
            def destinations(self):  # type: ignore[no-untyped-def]
                raise TokenizerError("invalid defined name")

        class FakeWorkbook:
            defined_names = {"Broken": BrokenDefinition()}

        for flag in (
            "DF_PROCESSING_SDK_WORKBOOK_RUNTIME_V2",
            "DF_PROCESSING_SDK_WORKBOOK_SEMANTIC_ENGINE_V1",
        ):
            with self.subTest(flag=flag), patch.dict(os.environ, {flag: "1"}):
                result = _defined_name_signatures(FakeWorkbook())
                self.assertEqual(result["Broken"]["destinations"], [])
                self.assertEqual(result["Broken"]["destination_parse_error"], "TokenizerError")

    def test_authorized_blocker_signature_changes_when_affected_cell_changes(self) -> None:
        first = AttemptResult(
            attempt_index=1,
            payload_summary="",
            script_path="",
            hygiene_report={},
            execution_result={},
            formula_validation_report={
                "repair_issues": [
                    {
                        "code": "formula_expression_not_lowered",
                        "cell": "Model!C10",
                        "runtime_disposition": "repair",
                    }
                ]
            },
        )
        same = copy.deepcopy(first)
        moved = copy.deepcopy(first)
        moved.formula_validation_report["repair_issues"][0]["cell"] = "Model!D10"

        self.assertEqual(
            _semantic_blocker_signature(first),
            _semantic_blocker_signature(same),
        )
        self.assertNotEqual(
            _semantic_blocker_signature(first),
            _semantic_blocker_signature(moved),
        )

    def test_successfully_patched_hygiene_issue_is_not_sent_back_to_model(self) -> None:
        feedback = _public_feedback_from_reports(
            hygiene_report={
                "issues": [
                    {
                        "code": "generated_workbook_self_assertion",
                        "severity": "error",
                        "patch_applied": True,
                    },
                    {
                        "code": "unresolved_script_problem",
                        "severity": "error",
                        "patch_applied": False,
                    },
                ]
            },
            finalizer_reports=[],
        )

        self.assertEqual(
            [item["code"] for item in feedback["failure_codes"]],
            ["unresolved_script_problem"],
        )


def _remove_core_namespace(source: Path, target: Path, prefix: str) -> None:
    declaration = re.compile(rb"\s+xmlns:" + re.escape(prefix.encode("ascii")) + rb'="[^"]+"')
    with zipfile.ZipFile(source, "r") as archive, zipfile.ZipFile(target, "w") as output:
        for entry in archive.infolist():
            payload = archive.read(entry)
            if entry.filename == "docProps/core.xml":
                payload, count = declaration.subn(b"", payload, count=1)
                if count != 1:
                    raise AssertionError(f"namespace not present: {prefix}")
            output.writestr(copy.copy(entry), payload)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


if __name__ == "__main__":
    unittest.main()
