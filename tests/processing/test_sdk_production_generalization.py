from __future__ import annotations

import ast
import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pandas as pd

import tableflow.processing.finalizers as finalizers
from tableflow.processing.agents.orchestrator import (
    _build_prompt_payload,
    _prompt_safe_payload,
)
from tableflow.processing.config import ProcessingClaudeSDKConfig
from tableflow.processing.entry import (
    OutputArtifactContract,
    OutputArtifactKind,
    ProcessingTask,
)
from tableflow.processing.prompts.system_prompts import (
    ORCHESTRATOR_SYSTEM,
    PROCESSING_OUTPUT_SCHEMA,
)
from tableflow.processing.runtime.guardrail_registry import build_guardrail_catalog
from tableflow.processing.runtime.incremental_execution import decide_incremental_route
from tableflow.processing.runtime.config import SDKProcessingConfig
from tableflow.processing.runtime.standalone_runner import (
    _assert_private_run_path_budget,
    run_processing_task,
)
from tableflow.processing.runtime.semantic_risk import (
    SemanticRiskReport,
    _check_source_column_retention,
)


_REPOSITORY_ROOT = Path(__file__).resolve().parents[2]


class SDKProductionGeneralizationTests(unittest.TestCase):
    def test_standalone_runner_uses_internal_sandbox_config(self) -> None:
        source = (
            _REPOSITORY_ROOT
            / "src"
            / "tableflow"
            / "processing"
            / "runtime"
            / "standalone_runner.py"
        ).read_text(encoding="utf-8")
        self.assertIn(
            "sandbox_enabled=sdk_cfg.stable_python_sandbox",
            source,
        )
        self.assertNotIn(
            "sandbox_enabled=config.stable_python_sandbox",
            source,
        )

    def test_semantic_runtime_has_no_dataset_or_task_identity_switches(self) -> None:
        repository = _REPOSITORY_ROOT
        runtime = repository / "src" / "tableflow" / "processing" / "runtime"
        modules = [
            runtime / "intent_classification.py",
            runtime / "ooxml_preflight.py",
            runtime / "tabular_ir.py",
            runtime / "workbook_evidence.py",
            runtime / "workbook_local_repair.py",
            runtime / "workbook_mutation_evidence.py",
            runtime / "workbook_public_profile.py",
            runtime / "workbook_semantic_compiler.py",
            runtime / "workbook_streaming.py",
            runtime / "workbook_transaction.py",
        ]
        forbidden_literals = {
            "spreadsheetbench",
            "sheetcopilot",
            "citbench",
            "quality_band",
            "financial_model",
        }
        forbidden_identifiers = {
            "benchmark_id",
            "dataset_id",
            "evaluator_result",
            "expected_answer",
            "gold_answer",
            "task_id",
        }

        violations: list[str] = []
        for path in modules:
            source = path.read_text(encoding="utf-8")
            lowered = source.casefold()
            for literal in forbidden_literals:
                if literal in lowered:
                    violations.append(f"{path.name}:literal:{literal}")
            tree = ast.parse(source, filename=str(path))
            identifiers = {
                node.id.casefold()
                for node in ast.walk(tree)
                if isinstance(node, ast.Name)
            }
            identifiers.update(
                argument.arg.casefold()
                for node in ast.walk(tree)
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                for argument in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs)
            )
            for identifier in forbidden_identifiers & identifiers:
                violations.append(f"{path.name}:identifier:{identifier}")

        self.assertEqual(violations, [])

    def test_production_guidance_has_no_known_task_column_or_sentence_patches(self) -> None:
        repository = _REPOSITORY_ROOT
        processing = repository / "src" / "tableflow" / "processing"
        paths = [
            processing / "agents" / "orchestrator.py",
            processing / "prompts" / "system_prompts.py",
            processing / "memory" / "lessons" / "core_table_lessons.yaml",
            *(processing / "hygiene" / "code" / "parts").glob("*.py"),
        ]
        forbidden = {
            "country_code",
            "processing_type",
            "vehicle_size",
            "interior_space",
            "neighborhood",
            "subarea",
            "bldg.type",
            "buildingcategory",
            "buildingsubtype",
            "date/poc",
            "inverse positional lookup",
            "ordered source slots",
        }
        violations = [
            f"{path.name}:{literal}"
            for path in paths
            for literal in forbidden
            if literal in path.read_text(encoding="utf-8").casefold()
        ]
        self.assertEqual(violations, [])

    def test_legacy_semantic_finalizers_are_absent_from_production_catalog(self) -> None:
        catalog = build_guardrail_catalog()
        sources = {
            str(item.get("source") or "")
            for item in catalog.get("guardrails") or []
            if isinstance(item, dict)
        }
        self.assertNotIn("workbook_public_finalizer", sources)
        self.assertFalse(hasattr(finalizers, "finalize_public_csv_output"))
        self.assertFalse(hasattr(finalizers, "finalize_public_workbook_output"))

    def test_split_does_not_imply_source_deletion_without_public_instruction(self) -> None:
        output = pd.DataFrame(
            columns=["FullName", "FirstName", "LastName"]
        )
        under_specified = SemanticRiskReport()
        _check_source_column_retention(
            "Split the FullName column into FirstName and LastName columns.",
            output,
            under_specified,
        )
        self.assertEqual(under_specified.blocking_issues, [])

        explicit_removal = SemanticRiskReport()
        _check_source_column_retention(
            "Split the FullName column into FirstName and LastName columns and remove the original column.",
            output,
            explicit_removal,
        )
        self.assertEqual(
            [item.code for item in explicit_removal.blocking_issues],
            ["split_source_column_retained_after_replace"],
        )

    def test_initial_prompt_excludes_heuristic_ir_optimizer_and_history(self) -> None:
        public_payload = {
            "task_objective": "Add a Total column.",
            "workspace_manifest": [],
            "data_profiling": {},
            "public_contracts": {},
            "tabular_ir": {"nodes": [{"primary_operation": "benchmark_guess"}]},
            "tabular_optimizer_plan": {"logical_plan": ["benchmark_guess"]},
            "query_optimizer_plan": {"logical_plan": ["benchmark_guess"]},
            "runtime_memory_summary": {"hard_lesson": "benchmark_guess"},
            "experience_replay": {"lessons": ["benchmark_guess"]},
        }

        safe = _prompt_safe_payload(public_payload)

        self.assertEqual(safe["task_objective"], "Add a Total column.")
        self.assertNotIn("tabular_ir", safe)
        self.assertNotIn("tabular_optimizer_plan", safe)
        self.assertNotIn("query_optimizer_plan", safe)
        self.assertNotIn("runtime_memory_summary", safe)
        self.assertNotIn("experience_replay", safe)

    def test_caller_output_contract_is_a_model_visible_public_fact(self) -> None:
        contract = {
            "schema_version": "dataflow.processing.output_artifact_contract.v1",
            "authority": "caller",
            "kind": "workbook",
            "modality": "xlsx",
            "preferred_name": "output.xlsx",
            "required_names": [],
            "minimum_count": 1,
            "accepted_extensions": [".xlsx", ".xlsm"],
            "filename_policy": "preferred_name_advisory_modality_required",
        }
        payload = _build_prompt_payload(
            task_objective="Complete the workbook.",
            score_rule="",
            workspace_manifest=[],
            workbook_task_contract={},
            data_profiling={},
            output_artifact_contract=contract,
            tabular_ir={"schema_version": "test", "nodes": []},
            optimizer_plan={"schema_version": "test", "logical_plan": []},
        )

        safe = _prompt_safe_payload(payload)

        self.assertEqual(safe["output_artifact_contract"]["kind"], "workbook")
        self.assertEqual(
            safe["output_artifact_contract"]["preferred_name"],
            "output.xlsx",
        )
        self.assertIn("caller-owned `output_artifact_contract`", ORCHESTRATOR_SYSTEM)
        self.assertIn("use `inspect_workbook` and `inspect_sheet`", ORCHESTRATOR_SYSTEM)

    def test_runner_passes_the_same_output_contract_to_model_and_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "input.csv"
            source.write_text("value\n1\n", encoding="utf-8")
            captured: dict[str, object] = {}

            async def capture_contract(**kwargs: object):
                captured.update(kwargs)
                raise RuntimeError("offline contract capture")

            task = ProcessingTask(
                task_id="output-contract-capture",
                task_objective="Return the completed workbook.",
                input_paths=[source],
                output_dir=root / "run",
                default_output_name="output.xlsx",
                output_artifact_contract=OutputArtifactContract(
                    kind=OutputArtifactKind.WORKBOOK
                ),
            )
            config = ProcessingClaudeSDKConfig(
                model_name="test-model",
                api_key="",
                base_url="",
                repair_rounds=0,
            )
            with patch(
                "tableflow.processing.runtime.standalone_runner."
                "_run_processing_orchestrator_with_task_timeout",
                side_effect=capture_contract,
            ):
                asyncio.run(run_processing_task(task=task, config=config))

            model_contract = captured["output_artifact_contract"]
            manifest = json.loads(
                (root / "run" / "run_manifest.json").read_text(encoding="utf-8")
            )
            self.assertEqual(model_contract, manifest["output_artifact_contract"])
            self.assertEqual(model_contract["kind"], "workbook")
            self.assertEqual(model_contract["preferred_name"], "output.xlsx")

    def test_default_runtime_uses_one_semantic_owner_without_incremental_router(self) -> None:
        managed_names = {
            "DF_PROCESSING_SDK_NODE_MODEL_ROUTING",
            "DF_PROCESSING_SDK_EXPLICIT_SUBAGENT_PREPASS",
            "DF_PROCESSING_SDK_INCREMENTAL_EXECUTION",
        }
        clean_environment = {
            key: value for key, value in os.environ.items() if key not in managed_names
        }
        with patch.dict(os.environ, clean_environment, clear=True):
            public_config = ProcessingClaudeSDKConfig(
                model_name="test-model",
                api_key="",
                base_url="",
            )
            internal_config = SDKProcessingConfig.from_state(
                {"request": {"model": "test-model"}}
            )

        self.assertEqual(public_config.incremental_execution, "off")
        self.assertFalse(public_config.node_model_routing)
        self.assertFalse(public_config.explicit_subagent_prepass)
        self.assertFalse(internal_config.node_model_routing)
        self.assertFalse(internal_config.explicit_subagent_prepass)
        with patch.dict(os.environ, clean_environment, clear=True):
            route = decide_incremental_route(
                tabular_ir={
                    "modality": "csv",
                    "nodes": [
                        {"node_id": "a", "operations": ["join"]},
                        {"node_id": "b", "operations": ["aggregate"]},
                    ],
                },
                model="test-model",
            )
        self.assertFalse(route.enabled)
        self.assertEqual(route.mode, "off")

    def test_legacy_heuristics_are_not_executed_on_the_default_hot_path(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "input.csv"
            source.write_text("value\n1\n", encoding="utf-8")
            config = ProcessingClaudeSDKConfig(
                model_name="test-model",
                api_key="",
                base_url="",
                script_replay_only=True,
                repair_rounds=0,
            )
            task = ProcessingTask(
                task_id="offline-hot-path",
                task_objective="Copy the table.",
                input_paths=[source],
                output_dir=root / "run",
            )
            forbidden = (
                "build_tabular_ir",
                "build_tabular_optimizer_plan",
                "build_memory_snapshot",
                "review_pre_final_lesson_guard",
                "review_generated_script",
                "review_plan_conformance",
                "review_semantic_risk",
                "build_reflection_context",
            )
            patches = [
                patch(
                    f"tableflow.processing.runtime.standalone_runner.{name}",
                    side_effect=AssertionError(f"legacy hot-path call: {name}"),
                )
                for name in forbidden
            ]
            for mocked in patches:
                mocked.start()
            try:
                result = asyncio.run(run_processing_task(task=task, config=config))
            finally:
                for mocked in reversed(patches):
                    mocked.stop()

            self.assertFalse(result.success)
            self.assertEqual(result.memory_snapshot["status"], "disabled")
            self.assertEqual(result.attempts[0].semantic_risk_report["status"], "disabled")
            manifest = json.loads(
                (root / "run" / "run_manifest.json").read_text(encoding="utf-8")
            )
            self.assertEqual(manifest["status"], "completed")
            self.assertNotIn("api_key", manifest["config"])
            self.assertTrue(manifest["runtime_sources"])
            self.assertEqual(manifest["private_layout"]["workspace_dir"], "w")
            self.assertTrue((root / "run" / "w" / "input.csv").is_file())
            self.assertTrue((root / "run" / "a" / "1" / "s.py").is_file())
            self.assertFalse((root / "run" / "workspace").exists())

    def test_windows_private_path_budget_fails_before_provider_work(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            while len(str(root)) < 230:
                root = root / ("deep" * 10)
            if os.name == "nt":
                with self.assertRaisesRegex(RuntimeError, "before_provider"):
                    _assert_private_run_path_budget(root)
            else:
                report = _assert_private_run_path_budget(root)
                self.assertEqual(report["status"], "not_applicable")

    def test_system_prompt_uses_typed_graph_without_benchmark_locks(self) -> None:
        lowered = ORCHESTRATOR_SYSTEM.casefold()
        self.assertIn("submit_operation_graph", lowered)
        self.assertIn("task_formula_graph", lowered)
        self.assertIn("lightest sound route", lowered)
        self.assertIn("solve it directly", lowered)
        self.assertNotIn('"operation_graph":', PROCESSING_OUTPUT_SCHEMA)
        self.assertIn('"frequency":', PROCESSING_OUTPUT_SCHEMA)
        self.assertIn('"scale": 1.0', PROCESSING_OUTPUT_SCHEMA)
        for forbidden in (
            "spreadsheetbench",
            "sheetcopilot",
            "join plan lock",
            "rule table ledger lock",
            "literal transform lock",
            "required compiler front-end",
        ):
            self.assertNotIn(forbidden, lowered)


if __name__ == "__main__":
    unittest.main()
