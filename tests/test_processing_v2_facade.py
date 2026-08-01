from __future__ import annotations

import json
from pathlib import Path

import pandas as pd

from tableflow.processing import ProcessingClaudeSDKConfig, ProcessingTask
from tableflow.processing.runtime.standalone_runner import AttemptResult, StandaloneRunResult
from tableflow.processing.v2 import DEFAULT_GENERAL_CAPABILITY_POLICY, ProcessingWorkflowV2
from tableflow.processing.v2.stages import summarize_validation


def _write_csv(path: Path, rows: list[dict[str, object]]) -> None:
    pd.DataFrame(rows).to_csv(path, index=False)


def test_v2_preview_builds_all_deterministic_layers_from_public_inputs(tmp_path: Path) -> None:
    customers = tmp_path / "customers.csv"
    orders = tmp_path / "orders.csv"
    _write_csv(
        customers,
        [
            {"customer_id": "C1", "region": "north"},
            {"customer_id": "C2", "region": "south"},
        ],
    )
    _write_csv(
        orders,
        [
            {"customer_id": "C1", "amount": 10},
            {"customer_id": "C1", "amount": 15},
            {"customer_id": "C2", "amount": 20},
        ],
    )
    task = ProcessingTask(
        task_id="must-not-drive-planning",
        task_objective=(
            "Rule 1: Left join input1 and input2 on customer_id. "
            "Rule 2: Aggregate amount by region. Output file: gt.csv"
        ),
        input_paths=[customers, orders],
        output_dir=tmp_path / "run",
        score_rule="hidden-evaluator-sentinel",
    )
    workflow = ProcessingWorkflowV2(
        ProcessingClaudeSDKConfig(
            model_name="openai/gpt-oss-120b",
            incremental_execution="force",
            api_key="",
            base_url="",
        )
    )

    preview = workflow.preview(task)
    payload = preview.to_dict()

    assert payload["profile"]["public_profile"]["profile_policy"]["gold_or_evaluator_used"] is False
    assert payload["planning"]["tabular_ir"]["schema_version"] == "dataflow.sdk_tabular_ir.v1"
    assert payload["planning"]["optimizer_plan"]["schema_version"] == "dataflow.sdk_tabular_optimizer_plan.v1"
    assert payload["planning"]["schema_plan"]["schema_version"] == "dataflow.sdk_ordered_schema_plan.v1"
    assert payload["planning"]["execution_route"]["schema_version"] == "dataflow.sdk_execution_route.v1"
    assert payload["planning"]["incremental_route"]["enabled"] is True
    serialized = json.dumps(payload, sort_keys=True)
    assert "must-not-drive-planning" not in serialized
    assert "hidden-evaluator-sentinel" not in serialized


def test_v2_policy_excludes_task_shaped_runtime_repairs() -> None:
    policy = DEFAULT_GENERAL_CAPABILITY_POLICY.to_dict()

    assert policy["public_evidence_only"] is True
    assert policy["finalizer_modes"] == ("contract_only", "off")
    assert "task_id_branching" in policy["forbidden_runtime_behaviors"]
    assert "semantic_finalizer_output_mutation" in policy["forbidden_runtime_behaviors"]


def test_v2_validation_summary_is_read_only_and_selects_the_runtime_attempt(tmp_path: Path) -> None:
    artifact = tmp_path / "gt.csv"
    artifact.write_text("value\n1\n", encoding="utf-8")
    attempt = AttemptResult(
        attempt_index=1,
        payload_summary="done",
        script_path=str(tmp_path / "solution.py"),
        hygiene_report={"blocking_issues": []},
        execution_result={"processed_files": [str(artifact)]},
        semantic_risk_report={"blocking_issues": [{"code": "join_payload_all_null"}]},
        accepted_for_runtime=False,
    )
    result = StandaloneRunResult(
        task_id="task",
        run_dir=str(tmp_path),
        attempts=[attempt],
        success=False,
        selected_attempt=1,
        sdk_usage={},
        transcript_path=str(tmp_path / "transcript.json"),
        public_profile_path=str(tmp_path / "public_profile.json"),
        tabular_ir_path=str(tmp_path / "tabular_ir.json"),
        optimizer_plan_path=str(tmp_path / "optimizer_plan.json"),
        schema_plan_path=str(tmp_path / "schema_plan.json"),
    )

    summary = summarize_validation(result)

    assert summary.runtime_accepted is False
    assert summary.selected_attempt == 1
    assert summary.blocking_issue_codes == ("join_payload_all_null",)
    assert summary.artifact_paths == (str(artifact),)
    assert artifact.read_text(encoding="utf-8") == "value\n1\n"
