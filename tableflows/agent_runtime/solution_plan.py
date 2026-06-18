from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from tableflows.agent_runtime.custom_cell_analyzer import CustomCellAnalysis, CustomCellAnalyzer
from tableflows.agent_runtime.operation_graph import OperationGraph
from tableflows.agent_runtime.step_trace import StepRecord
from tableflows.contracts import OutputContract, TaskContract


class PlanModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SolutionOperation(PlanModel):
    op_type: str
    source_step_id: str = ""
    input_refs: list[str] = Field(default_factory=list)
    output_ref: str = ""
    parameters: dict[str, Any] = Field(default_factory=dict)
    supported: bool = True


class SolutionPlan(PlanModel):
    input_files: list[str] = Field(default_factory=list)
    operations: list[SolutionOperation] = Field(default_factory=list)
    final_projection: list[str] = Field(default_factory=list)
    output_path: str = "gt.csv"
    required_assertions: list[str] = Field(default_factory=list)
    unsupported_steps: list[str] = Field(default_factory=list)
    synthesis_mode: Literal["deterministic", "model_assisted", "blocked"] = "blocked"
    blocked_reasons: list[str] = Field(default_factory=list)
    custom_cell_analysis: list[dict[str, Any]] = Field(default_factory=list)
    lifted_operations: list[dict[str, Any]] = Field(default_factory=list)
    unsupported_custom_cells: list[dict[str, Any]] = Field(default_factory=list)
    lift_success_rate: float | None = None


class SolutionPlanBuilder:
    @staticmethod
    def from_graph(
        graph: OperationGraph,
        records: list[StepRecord],
        output_contract: OutputContract,
        *,
        task_contract: TaskContract | None = None,
    ) -> SolutionPlan:
        del graph
        known_outputs: set[str] = set()
        operations: list[SolutionOperation] = []
        unsupported: list[str] = []
        blocked: list[str] = []
        custom_analysis: list[dict[str, Any]] = []
        lifted_operations: list[dict[str, Any]] = []
        unsupported_custom_cells: list[dict[str, Any]] = []
        input_files = sorted(
            {
                ref.path
                for record in records
                for ref in record.input_refs
                if ref.path.endswith(".csv") and not ref.path.startswith("_agent_temp")
            }
        )
        for record in records:
            if not record.success:
                continue
            op = SolutionPlanBuilder._operation_from_record(record, task_contract=task_contract, output_contract=output_contract)
            if op is None:
                continue
            analysis = op.parameters.get("custom_cell_analysis")
            if isinstance(analysis, dict):
                custom_analysis.append(analysis)
                if analysis.get("status") == "lifted":
                    lifted_operations.append({"step_id": record.step_id, "operation": op.model_dump(mode="json")})
                elif record.action == "run_python_cell":
                    unsupported_custom_cells.append({"step_id": record.step_id, "analysis": analysis})
            missing_deps = [
                ref
                for ref in op.input_refs
                if ref.startswith("_agent_temp") and ref not in known_outputs
            ]
            if missing_deps:
                op.supported = False
                blocked.append(f"{record.step_id} missing dependencies: {missing_deps}")
            if not op.supported:
                unsupported.append(record.step_id)
                if not missing_deps:
                    blocked.append(f"{record.step_id} unsupported operation: {op.op_type}")
            operations.append(op)
            if op.output_ref:
                known_outputs.add(op.output_ref)
        final_projection = list(output_contract.expected_columns or [])
        if output_contract.projection_contract and output_contract.projection_contract.expected_columns:
            final_projection = list(output_contract.projection_contract.expected_columns)
        assertions = ["output_file_created"]
        if final_projection:
            assertions.extend(["required_columns_present", "exact_column_order"])
        mode: Literal["deterministic", "model_assisted", "blocked"] = "deterministic"
        if unsupported or blocked:
            mode = "blocked"
        if not operations:
            mode = "blocked"
            blocked.append("no supported operations")
        custom_count = len(custom_analysis)
        lift_rate = (len(lifted_operations) / custom_count) if custom_count else None
        return SolutionPlan(
            input_files=input_files,
            operations=operations,
            final_projection=final_projection,
            output_path=output_contract.output_path or "gt.csv",
            required_assertions=assertions,
            unsupported_steps=unsupported,
            synthesis_mode=mode,
            blocked_reasons=blocked,
            custom_cell_analysis=custom_analysis,
            lifted_operations=lifted_operations,
            unsupported_custom_cells=unsupported_custom_cells,
            lift_success_rate=lift_rate,
        )

    @staticmethod
    def _operation_from_record(
        record: StepRecord,
        *,
        task_contract: TaskContract | None = None,
        output_contract: OutputContract | None = None,
    ) -> SolutionOperation | None:
        data = record.provenance_delta.get("operation") or {}
        input_refs = [ref.ref for ref in record.input_refs]
        output_ref = record.output_ref.ref if record.output_ref else ""
        if record.action == "try_join":
            return SolutionOperation(
                op_type="join",
                source_step_id=record.step_id,
                input_refs=input_refs,
                output_ref=output_ref,
                parameters={
                    "left_path": data.get("left_path") or (input_refs[0] if input_refs else ""),
                    "right_path": data.get("right_path") or (input_refs[1] if len(input_refs) > 1 else ""),
                    "left_key": data.get("left_key") or record.arguments.get("left_key"),
                    "right_key": data.get("right_key") or record.arguments.get("right_key"),
                    "how": data.get("how") or record.arguments.get("how", "inner"),
                },
            )
        if record.action == "try_groupby":
            return SolutionOperation(
                op_type="groupby",
                source_step_id=record.step_id,
                input_refs=input_refs,
                output_ref=output_ref,
                parameters={"keys": data.get("keys") or record.arguments.get("keys", []), "aggregations": data.get("aggregations") or record.arguments.get("aggregations", [])},
            )
        if record.action == "try_filter":
            return SolutionOperation(
                op_type="filter",
                source_step_id=record.step_id,
                input_refs=input_refs,
                output_ref=output_ref,
                parameters={"condition": data.get("condition") or record.arguments.get("condition", "")},
            )
        if record.action == "try_sort":
            return SolutionOperation(
                op_type="sort",
                source_step_id=record.step_id,
                input_refs=input_refs,
                output_ref=output_ref,
                parameters={"keys": data.get("keys") or record.arguments.get("keys", []), "ascending": data.get("ascending") or record.arguments.get("ascending", True)},
            )
        if record.action == "apply_groupwise_mode_fill":
            return SolutionOperation(
                op_type="groupwise_mode_fill",
                source_step_id=record.step_id,
                input_refs=input_refs,
                output_ref=output_ref,
                parameters={
                    "group_keys": data.get("group_keys") or record.arguments.get("group_keys", []),
                    "target_column": data.get("target_column") or record.arguments.get("target_column") or record.arguments.get("value_column"),
                    "tie_policy": data.get("tie_policy") or record.arguments.get("tie_policy", "first"),
                    "fallback_value": data.get("fallback_value") if "fallback_value" in data else record.arguments.get("fallback_value"),
                },
            )
        if record.action in {"diagnose_groupwise_mode", "diagnose_mapping_coverage", "compare_value_sets", "diagnose_duplicates"}:
            return None
        if record.action == "save_final_output":
            return SolutionOperation(op_type="write_csv", source_step_id=record.step_id, input_refs=input_refs, output_ref=output_ref)
        if record.action == "run_python_cell":
            analysis: CustomCellAnalysis = CustomCellAnalyzer.analyze(
                record,
                task_contract=task_contract,
                output_contract=output_contract,
            )
            if analysis.lifted_operation is not None:
                lifted = analysis.lifted_operation
                parameters = dict(lifted.parameters)
                parameters["custom_cell_analysis"] = analysis.model_dump(mode="json")
                return SolutionOperation(
                    op_type=lifted.op_type,
                    source_step_id=record.step_id,
                    input_refs=lifted.input_refs or input_refs,
                    output_ref=lifted.output_ref or output_ref,
                    parameters=parameters,
                    supported=True,
                )
            return SolutionOperation(
                op_type="custom_python_cell",
                source_step_id=record.step_id,
                input_refs=input_refs,
                output_ref=output_ref,
                parameters={
                    "code_snippet": record.code_snippet,
                    "observation_summary": record.observation_summary,
                    "custom_cell_analysis": analysis.model_dump(mode="json"),
                },
                supported=False,
            )
        return None
