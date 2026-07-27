"""Clean public orchestration API for the Processing V2 workflow."""

from __future__ import annotations

import asyncio

from processing_sdk_cc.internal.config import ProcessingClaudeSDKConfig
from processing_sdk_cc.internal.entry import ProcessingTask
from processing_sdk_cc.internal.runtime.standalone_runner import run_processing_task
from processing_sdk_cc.v2.contracts import WorkflowPreview, WorkflowRunResult
from processing_sdk_cc.v2.policy import DEFAULT_GENERAL_CAPABILITY_POLICY
from processing_sdk_cc.v2.stages import build_planning_stage, build_profile_stage, summarize_validation


class ProcessingWorkflowV2:
    """Profile, plan, execute, validate, and repair a public table task."""

    def __init__(self, config: ProcessingClaudeSDKConfig | None = None) -> None:
        self.config = config or ProcessingClaudeSDKConfig()

    def preview(self, task: ProcessingTask) -> WorkflowPreview:
        """Return deterministic planning artifacts without contacting a provider."""

        profile = build_profile_stage(task)
        planning = build_planning_stage(task, profile, self.config)
        return WorkflowPreview(
            profile=profile,
            planning=planning,
            policy=DEFAULT_GENERAL_CAPABILITY_POLICY.to_dict(),
        )

    async def run_async(self, task: ProcessingTask) -> WorkflowRunResult:
        """Run the production Claude Agent SDK path and summarize its evidence."""

        result = await run_processing_task(task=task, config=self.config)
        return WorkflowRunResult(run=result, validation=summarize_validation(result))

    def run(self, task: ProcessingTask) -> WorkflowRunResult:
        return asyncio.run(self.run_async(task))
