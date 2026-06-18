from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from tableflows.contracts import OutputContract, SchemaLinkReport, TaskContract


class GenerationCheck(BaseModel):
    model_config = ConfigDict(extra="forbid")

    check_id: str
    description: str
    required: bool = True
    source: str = "public_contract"


class GenerationConstraints(BaseModel):
    model_config = ConfigDict(extra="forbid")

    required_checks: list[GenerationCheck] = Field(default_factory=list)
    required_contract_fields: list[str] = Field(default_factory=list)
    forbidden_behaviors: list[str] = Field(default_factory=list)
    required_provenance_fields: list[str] = Field(default_factory=list)
    selected_operator_skeletons: list[dict[str, Any]] = Field(default_factory=list)
    final_output_assertions: list[str] = Field(default_factory=list)
    repair_sensitive_fields: list[str] = Field(default_factory=list)
    ambiguity_warnings: list[str] = Field(default_factory=list)


REQUIRED_PROVENANCE_FIELDS = [
    "input_files_read",
    "columns_used",
    "joins_performed",
    "join_keys",
    "join_how",
    "join_cardinality",
    "groupby_keys",
    "aggregation_functions",
    "numeric_formulas",
    "numeric_parameters",
    "fallback_values",
    "sort_keys",
    "top_k",
    "sort_before_projection",
    "final_projection_columns",
    "output_path",
    "operators",
]


def build_generation_constraints(
    *,
    task_contract: TaskContract,
    output_contract: OutputContract,
    schema_link_report: SchemaLinkReport | None = None,
    skeleton_selection: dict[str, Any] | None = None,
) -> GenerationConstraints:
    checks: list[GenerationCheck] = [
        GenerationCheck(check_id="output_artifact_exists", description="The script must write gt.csv in the working directory."),
        GenerationCheck(check_id="no_hidden_oracle_access", description="The script must not read eval.py, gold, hidden answers, parent directories, or network resources."),
    ]
    fields = ["task_text", "required_input_artifacts"]
    assertions = ["assert os.path.exists(output_path)"]
    repair_sensitive = ["output_path"]
    warnings: list[str] = []

    if output_contract.expected_columns:
        checks.append(GenerationCheck(check_id="output_schema_exact", description="Output columns must exactly match OutputContract order."))
        fields.append("output_contract.expected_columns")
        assertions.append("assert list(out.columns) == expected_columns")
        assertions.append("assert not any(str(col).startswith('_') for col in out.columns)")
        repair_sensitive.extend(["expected_columns", "final_projection_columns"])
    if task_contract.join_contracts or task_contract.joins:
        checks.append(GenerationCheck(check_id="join_contracts_respected", description="Use only public join keys and do not collapse one-to-many joins unless the contract allows it."))
        fields.append("task_contract.join_contracts")
        repair_sensitive.extend(["join_keys", "join_how", "join_cardinality"])
    if task_contract.aggregation_contracts or task_contract.aggregation_functions:
        checks.append(GenerationCheck(check_id="aggregation_grain_respected", description="Group by the public grain and use named aggregation outputs."))
        fields.append("task_contract.aggregation_contracts")
        repair_sensitive.extend(["groupby_keys", "aggregation_functions"])
    if task_contract.sort_contracts or task_contract.sort_rules or output_contract.sort_keys:
        checks.append(GenerationCheck(check_id="sort_topk_respected", description="Apply sort and top-k before final projection when sort keys are projected away."))
        fields.append("task_contract.sort_contracts")
        repair_sensitive.extend(["sort_keys", "top_k"])
    if task_contract.numeric_definition_contracts or task_contract.numeric_rules or task_contract.normalization_rules:
        checks.append(GenerationCheck(check_id="numeric_definition_respected", description="Implement numeric transforms with explicit parameters such as ddof, min/max range, ratio, and rounding."))
        fields.append("task_contract.numeric_definition_contracts")
        repair_sensitive.extend(["numeric_formulas", "numeric_parameters", "rounding"])
    if task_contract.fallback_contracts or task_contract.null_fallback_rules:
        checks.append(GenerationCheck(check_id="fallback_semantics_respected", description="Fill fallback/default values only when the public contract specifies the policy."))
        fields.append("task_contract.fallback_contracts")
        repair_sensitive.append("fallback_values")
    if schema_link_report and schema_link_report.ambiguity_rate > 0.35:
        warnings.append("Schema links are ambiguous; do not invent low-confidence joins or column mappings.")
    if task_contract.ambiguity_flags:
        warnings.extend(task_contract.ambiguity_flags)

    selection = skeleton_selection or {"selected": [], "blocked": []}
    selected = list(selection.get("selected") or [])

    return GenerationConstraints(
        required_checks=checks,
        required_contract_fields=sorted(set(fields)),
        forbidden_behaviors=[
            "Do not infer extra final output columns.",
            "Do not leave helper columns in gt.csv.",
            "Do not collapse one-to-many joins unless the public contract explicitly allows it.",
            "Do not read gold, answer, hidden, solution, eval.py, parent directories, repository files, or network resources.",
            "Do not hardcode task ids or benchmark-specific answers.",
            "Do not silently change TaskContract or OutputContract.",
        ],
        required_provenance_fields=REQUIRED_PROVENANCE_FIELDS,
        selected_operator_skeletons=selected,
        final_output_assertions=assertions,
        repair_sensitive_fields=sorted(set(repair_sensitive)),
        ambiguity_warnings=warnings,
    )


def constraints_prompt(constraints: GenerationConstraints) -> str:
    return (
        "GenerationConstraints (public, must be applied before writing code):\n"
        + constraints.model_dump_json(indent=2)
        + "\n\nUse these constraints as pre-generation requirements. Include the final assertions in the Python script using only public data."
    )
