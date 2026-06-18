from __future__ import annotations

from typing import Any


RUNTIME_STAGE_CONTRACTS: dict[str, dict[str, Any]] = {
    "planner": {
        "stage": "planner",
        "purpose": "Turn WorkbookProfile and TaskContract into a public, auditable PlanIR.",
        "allowed_inputs": [
            "task_objective",
            "workbook_profile",
            "task_contract",
            "public_score_rule_text",
            "workflow_features",
        ],
        "allowed_outputs": [
            "plan_ir",
            "operator_skill_request",
            "public_validator_request",
        ],
        "forbidden_inputs": [
            "hidden_answer",
            "ground_truth",
            "official_benchmark_score",
            "evaluator_diff",
            "task_id_specific_patch",
        ],
    },
    "executor": {
        "stage": "executor",
        "purpose": "Inspect public inputs and produce executable table-processing code or explicit tool actions.",
        "allowed_inputs": [
            "task_objective",
            "raw_input_files",
            "workspace_inputs",
            "workbook_profile",
            "task_contract",
            "plan_ir",
            "operator_skills",
            "public_error_rules",
        ],
        "allowed_outputs": [
            "generated_code",
            "tool_trace",
            "output_artifacts",
        ],
        "forbidden_inputs": [
            "hidden_answer",
            "ground_truth",
            "official_benchmark_score",
            "evaluator_diff",
            "unrelated_repository_files",
        ],
    },
    "verifier": {
        "stage": "verifier",
        "purpose": "Run answer-free public checks over produced artifacts and contract constraints.",
        "allowed_inputs": [
            "output_artifacts",
            "task_contract",
            "input_hashes_before",
            "raw_input_files",
        ],
        "allowed_outputs": [
            "public_validation_status",
            "public_failure_codes",
            "public_warnings",
        ],
        "forbidden_inputs": [
            "hidden_answer",
            "ground_truth",
            "official_benchmark_score",
            "official_benchmark_diff",
        ],
    },
    "repair": {
        "stage": "repair",
        "purpose": "Repair only bounded failures from public validators or runtime errors.",
        "allowed_inputs": [
            "generated_code",
            "runtime_errors",
            "public_failure_codes",
            "public_warnings",
            "task_contract",
            "plan_ir",
            "operator_skills",
            "public_error_rules",
        ],
        "allowed_outputs": [
            "repaired_code",
            "repair_reason",
        ],
        "forbidden_inputs": [
            "hidden_answer",
            "ground_truth",
            "official_benchmark_score",
            "official_benchmark_diff",
            "evaluator_diff",
            "task_id_specific_patch",
        ],
    },
}


NODE_STAGE_MAP: dict[str, str] = {
    "intent_understanding": "planner",
    "data_profiling": "planner",
    "decompositer": "planner",
    "decomposition_codes": "planner",
    "generator": "executor",
    "evaluator": "verifier",
    "public_validator": "verifier",
    "debugger": "repair",
    "summarizer": "verifier",
}


def build_agent_runtime_contract(
    *,
    task_contract: dict[str, Any] | None = None,
    plan_ir: dict[str, Any] | None = None,
    workflow_features: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build an answer-free runtime contract for the Agent control loop."""

    contract = task_contract if isinstance(task_contract, dict) else {}
    plan = plan_ir if isinstance(plan_ir, dict) else {}
    features = workflow_features if isinstance(workflow_features, dict) else {}
    step_ids = [
        str(step.get("id"))
        for step in plan.get("steps", []) or []
        if isinstance(step, dict) and step.get("id")
    ]
    stage_sequence = _stage_sequence_for_plan(step_ids)
    stages = {
        name: _stage_record(name, step_ids=step_ids)
        for name in stage_sequence
        if name in RUNTIME_STAGE_CONTRACTS
    }
    return {
        "schema_version": "p2.agent_runtime_contract.v1",
        "runtime": "claude_agent_sdk_node_replacement",
        "contract_basis": "public_task_contract_workbook_profile_plan_ir",
        "stage_sequence": stage_sequence,
        "node_stage_map": dict(NODE_STAGE_MAP),
        "stages": stages,
        "enabled_features": {
            key: bool(value)
            for key, value in (features.get("features", {}) if isinstance(features.get("features"), dict) else {}).items()
        },
        "operation_hints": contract.get("operation_hints", {}) if isinstance(contract, dict) else {},
        "public_repair_policy": contract.get("repair_policy", {}) if isinstance(contract, dict) else {},
        "forbidden_global_inputs": sorted(
            {
                forbidden
                for stage in stages.values()
                for forbidden in stage.get("forbidden_inputs", []) or []
            }
        ),
    }


def runtime_context_for_node(runtime_contract: dict[str, Any] | None, node_name: str) -> dict[str, Any]:
    """Return the stage contract relevant to one workflow/SDK node."""

    runtime = runtime_contract if isinstance(runtime_contract, dict) else {}
    node_map = runtime.get("node_stage_map", {}) if isinstance(runtime.get("node_stage_map"), dict) else {}
    stage_name = str(node_map.get(node_name, "") or NODE_STAGE_MAP.get(node_name, ""))
    stages = runtime.get("stages", {}) if isinstance(runtime.get("stages"), dict) else {}
    stage = stages.get(stage_name, {}) if stage_name else {}
    return {
        "runtime_schema_version": runtime.get("schema_version"),
        "node": node_name,
        "stage": stage_name,
        "stage_contract": stage,
        "forbidden_global_inputs": runtime.get("forbidden_global_inputs", []),
    }


def _stage_sequence_for_plan(step_ids: list[str]) -> list[str]:
    sequence = ["planner", "executor", "verifier"]
    if "bounded_repair" in step_ids:
        sequence.append("repair")
    return sequence


def _stage_record(stage_name: str, *, step_ids: list[str]) -> dict[str, Any]:
    base = RUNTIME_STAGE_CONTRACTS[stage_name]
    return {
        **base,
        "plan_step_ids": _stage_plan_steps(stage_name, step_ids),
        "public_contract_only": True,
        "official_evaluator_visible": False,
    }


def _stage_plan_steps(stage_name: str, step_ids: list[str]) -> list[str]:
    if stage_name == "planner":
        return ["inspect_inputs"] if "inspect_inputs" in step_ids else []
    if stage_name == "executor":
        return [
            step_id
            for step_id in step_ids
            if step_id
            not in {
                "inspect_inputs",
                "public_verify",
                "bounded_repair",
            }
        ]
    if stage_name == "verifier":
        return [step_id for step_id in step_ids if step_id in {"public_verify", "write_outputs"}]
    if stage_name == "repair":
        return [step_id for step_id in step_ids if step_id == "bounded_repair"]
    return []
