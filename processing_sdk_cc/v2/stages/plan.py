"""Semantic IR, optimizer, and execution-routing stage."""

from __future__ import annotations

from dataclasses import asdict

from processing_sdk_cc.internal.config import ProcessingClaudeSDKConfig
from processing_sdk_cc.internal.entry import ProcessingTask
from processing_sdk_cc.internal.runtime.incremental_execution import decide_incremental_route
from processing_sdk_cc.internal.runtime.tabular_ir import build_tabular_ir
from processing_sdk_cc.internal.runtime.tabular_optimizer import build_tabular_optimizer_plan
from processing_sdk_cc.v2.contracts import PlanningStageResult, ProfileStageResult


def build_planning_stage(
    task: ProcessingTask,
    profile: ProfileStageResult,
    config: ProcessingClaudeSDKConfig,
) -> PlanningStageResult:
    """Build all deterministic plans without invoking a model or evaluator."""

    tabular_ir = build_tabular_ir(
        task_objective=task.task_objective,
        workspace_manifest=list(profile.workspace_manifest),
        data_profiling=profile.public_profile,
        workbook_task_contract=task.workbook_task_contract,
    )
    optimizer_plan = build_tabular_optimizer_plan(
        task_objective=task.task_objective,
        data_profiling=profile.public_profile,
        tabular_ir=tabular_ir,
    )
    incremental_route = decide_incremental_route(
        tabular_ir=tabular_ir,
        model=config.model_name,
        mode=config.incremental_execution,
    )
    return PlanningStageResult(
        tabular_ir=tabular_ir,
        optimizer_plan=optimizer_plan,
        schema_plan=optimizer_plan.get("schema_plan") or {},
        execution_route=optimizer_plan.get("execution_route") or {},
        incremental_route=asdict(incremental_route),
    )
