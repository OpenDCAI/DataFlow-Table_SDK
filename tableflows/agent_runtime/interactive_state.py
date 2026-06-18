from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


ActionName = Literal[
    "preview_table",
    "inspect_table",
    "profile_columns",
    "column_stats",
    "value_counts",
    "infer_join_keys",
    "try_join",
    "try_groupby",
    "try_sort",
    "try_filter",
    "diagnose_groupwise_mode",
    "apply_groupwise_mode_fill",
    "diagnose_mapping_coverage",
    "compare_value_sets",
    "diagnose_duplicates",
    "run_python_cell",
    "validate_intermediate",
    "save_final_output",
    "check_final_schema",
    "finalize",
    "fail",
]


class RuntimeModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AgentAction(RuntimeModel):
    thought_summary: str = ""
    action: ActionName
    arguments: dict[str, Any] = Field(default_factory=dict)
    expected_observation: str = ""
    risk: str = ""


class ToolObservation(RuntimeModel):
    tool: str
    ok: bool
    summary: str = ""
    data: dict[str, Any] = Field(default_factory=dict)
    artifact_path: str | None = None
    error: str | None = None


class ExecutedStep(RuntimeModel):
    step_index: int
    action: AgentAction
    observation: ToolObservation
    successful: bool = False


class InteractiveTableAgentState(RuntimeModel):
    task_id: str = ""
    task_text: str = ""
    input_files: list[str] = Field(default_factory=list)
    table_profiles: dict[str, dict[str, Any]] = Field(default_factory=dict)
    explored_columns: dict[str, list[str]] = Field(default_factory=dict)
    candidate_keys: list[dict[str, Any]] = Field(default_factory=list)
    intermediate_artifacts: list[str] = Field(default_factory=list)
    operation_plan: list[dict[str, Any]] = Field(default_factory=list)
    executed_steps: list[ExecutedStep] = Field(default_factory=list)
    observations: list[dict[str, Any]] = Field(default_factory=list)
    failed_assumptions: list[str] = Field(default_factory=list)
    final_code_cells: list[str] = Field(default_factory=list)
    final_output_path: str | None = None

    def record_observation(self, observation: ToolObservation) -> None:
        self.observations.append(observation.model_dump(mode="json"))
        if observation.artifact_path:
            self.intermediate_artifacts.append(observation.artifact_path)
        data = observation.data
        if observation.tool in {"inspect_table", "profile_columns", "preview_table"}:
            path = str(data.get("path") or data.get("file") or "")
            columns = data.get("columns") or []
            if path and isinstance(columns, list):
                self.explored_columns[path] = [str(col) for col in columns]
        if observation.tool == "infer_join_keys":
            self.candidate_keys.extend(list(data.get("candidate_key_pairs") or []))
        if observation.tool == "run_python_cell" and data.get("code"):
            self.final_code_cells.append(str(data["code"]))

    def add_step(self, action: AgentAction, observation: ToolObservation) -> ExecutedStep:
        step = ExecutedStep(
            step_index=len(self.executed_steps),
            action=action,
            observation=observation,
            successful=bool(observation.ok),
        )
        self.executed_steps.append(step)
        self.record_observation(observation)
        return step

    def compressed_for_prompt(self, max_observations: int = 10) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "input_files": self.input_files,
            "table_profiles": self.table_profiles,
            "explored_columns": self.explored_columns,
            "candidate_keys": self.candidate_keys[-20:],
            "intermediate_artifacts": self.intermediate_artifacts[-20:],
            "operation_plan": self.operation_plan,
            "recent_steps": [
                {
                    "step_index": step.step_index,
                    "action": step.action.action,
                    "arguments": step.action.arguments,
                    "ok": step.observation.ok,
                    "summary": step.observation.summary,
                    "artifact_path": step.observation.artifact_path,
                    "data": step.observation.data,
                }
                for step in self.executed_steps[-max_observations:]
            ],
            "failed_assumptions": self.failed_assumptions[-10:],
            "final_output_path": self.final_output_path,
        }
