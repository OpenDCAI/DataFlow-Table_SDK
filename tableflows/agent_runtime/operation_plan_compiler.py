from __future__ import annotations

from typing import Any

from tableflows.agent_runtime.operation_plan import OperationPlan, OperationPlanStep
from tableflows.agent_runtime.solution_compiler import compile_solution_plan_to_pandas
from tableflows.agent_runtime.solution_plan import SolutionOperation, SolutionPlan


def operation_plan_to_solution_plan(plan: OperationPlan) -> SolutionPlan:
    ref_aliases: dict[str, str] = {}
    operations: list[SolutionOperation] = []
    for step in plan.operations:
        if step.op == "read_csv":
            path = str(step.parameters.get("path") or (step.input_refs[0] if step.input_refs else ""))
            if step.output_ref and path:
                ref_aliases[step.output_ref] = path
            continue
        parameters: dict[str, Any] = dict(step.parameters)
        input_refs = [ref_aliases.get(ref, ref) for ref in step.input_refs]
        if step.op == "join":
            if "left_path" in parameters:
                parameters["left_path"] = ref_aliases.get(str(parameters["left_path"]), str(parameters["left_path"]))
            if "right_path" in parameters:
                parameters["right_path"] = ref_aliases.get(str(parameters["right_path"]), str(parameters["right_path"]))
        operations.append(
            SolutionOperation(
                op_type="groupby_aggregate" if step.op == "groupby_aggregate" else step.op,
                source_step_id=step.step_id,
                input_refs=input_refs,
                output_ref=step.output_ref,
                parameters=parameters,
                supported=True,
            )
        )
    return SolutionPlan(
        input_files=list(plan.input_files),
        operations=operations,
        final_projection=list(plan.final_projection),
        output_path=plan.output_path or "gt.csv",
        required_assertions=["output_file_created", "required_columns_present", "exact_column_order"],
        synthesis_mode="deterministic",
    )


def compile_operation_plan_to_pandas(plan: OperationPlan, output_path_dir: str = "output_dir") -> str:
    solution_plan = operation_plan_to_solution_plan(plan)
    return compile_solution_plan_to_pandas(solution_plan, output_path_dir=output_path_dir)

