from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from tableflows.contracts import OutputContract, TaskContract


@dataclass(frozen=True)
class OperatorSkeleton:
    id: str
    trigger_conditions: list[str]
    required_contract_fields: list[str]
    required_schema_links: list[str]
    code_template: str
    provenance_fields: list[str]
    postconditions: list[str]


@dataclass
class OperatorRegistry:
    operators: dict[str, OperatorSkeleton] = field(default_factory=dict)

    def register(self, skeleton: OperatorSkeleton) -> None:
        self.operators[skeleton.id] = skeleton

    def get(self, name: str) -> OperatorSkeleton:
        return self.operators[name]

    def all(self) -> list[OperatorSkeleton]:
        return [self.operators[key] for key in sorted(self.operators)]


def default_operator_registry() -> OperatorRegistry:
    registry = OperatorRegistry()
    registry.register(
        OperatorSkeleton(
            id="table.schema_project_exact",
            trigger_conditions=["OutputContract.expected_columns is non-empty"],
            required_contract_fields=["OutputContract.expected_columns"],
            required_schema_links=[],
            code_template=(
                "expected_columns = [...]\n"
                "out = out.loc[:, expected_columns]\n"
                "assert list(out.columns) == expected_columns\n"
                "assert not any(str(col).startswith('_') for col in out.columns)"
            ),
            provenance_fields=["final_projection_columns", "output_path", "operators"],
            postconditions=["gt.csv has exactly expected columns in order", "no helper columns in final output"],
        )
    )
    registry.register(
        OperatorSkeleton(
            id="table.left_preserve_join",
            trigger_conditions=["JoinContract has left/right/how/keys and how is left or inner"],
            required_contract_fields=["JoinContract.left_table", "JoinContract.right_table", "JoinContract.left_on", "JoinContract.right_on", "JoinContract.how"],
            required_schema_links=["join key candidates"],
            code_template=(
                "left_rows = len(left)\n"
                "out = left.merge(right, how=how, left_on=left_on, right_on=right_on, validate=validate_mode)\n"
                "if how == 'left' and right_key_unique:\n"
                "    assert len(out) == left_rows\n"
                "elif how == 'left':\n"
                "    assert len(out) >= left_rows"
            ),
            provenance_fields=["joins_performed", "join_keys", "join_how", "join_cardinality", "operators"],
            postconditions=["left join preserves left rows when right key uniqueness is known", "join metadata is written to provenance"],
        )
    )
    registry.register(
        OperatorSkeleton(
            id="table.groupby_named_aggregation",
            trigger_conditions=["AggregationContract has source_table, groupby_keys, and named aggregations"],
            required_contract_fields=["AggregationContract.source_table", "AggregationContract.groupby_keys", "AggregationContract.aggregations"],
            required_schema_links=["aggregation source columns"],
            code_template=(
                "named_aggs = {'out_col': ('source_col', 'sum')}\n"
                "out = df.groupby(groupby_keys, dropna=False).agg(**named_aggs).reset_index()\n"
                "assert set(groupby_keys).issubset(out.columns)"
            ),
            provenance_fields=["groupby_keys", "aggregation_functions", "operators"],
            postconditions=["aggregation grain matches groupby keys", "named output columns are explicit"],
        )
    )
    registry.register(
        OperatorSkeleton(
            id="table.sort_topk_before_projection",
            trigger_conditions=["SortContract or OutputContract.sort_keys is present"],
            required_contract_fields=["SortContract.sort_keys"],
            required_schema_links=["sort columns"],
            code_template=(
                "out = out.sort_values(by=sort_by, ascending=ascending, kind='mergesort', na_position='last')\n"
                "if top_k is not None:\n"
                "    out = out.head(top_k)\n"
                "# sort before projection if sort keys are not final output columns"
            ),
            provenance_fields=["sort_keys", "top_k", "sort_before_projection", "operators"],
            postconditions=["sort keys/directions are recorded", "top-k row bound is recorded when present"],
        )
    )
    registry.register(
        OperatorSkeleton(
            id="table.numeric_transform_zscore_minmax_ratio",
            trigger_conditions=["NumericDefinitionContract exists"],
            required_contract_fields=["NumericDefinitionContract.method", "NumericDefinitionContract.parameters"],
            required_schema_links=["numeric source columns"],
            code_template=(
                "series = pd.to_numeric(df[source_col], errors='coerce')\n"
                "if method == 'z_score':\n"
                "    out[target_col] = (series - series.mean()) / series.std(ddof=ddof)\n"
                "elif method == 'min_max':\n"
                "    out[target_col] = (series - series.min()) / (series.max() - series.min())"
            ),
            provenance_fields=["numeric_formulas", "numeric_parameters", "operators"],
            postconditions=["numeric transform parameters are explicit", "rounding is applied only when contract specifies it"],
        )
    )
    registry.register(
        OperatorSkeleton(
            id="table.fallback_fill_unknown",
            trigger_conditions=["FallbackContract has target_columns and fallback_value"],
            required_contract_fields=["FallbackContract.target_columns", "FallbackContract.fallback_value"],
            required_schema_links=["fallback target columns"],
            code_template=(
                "for col in target_columns:\n"
                "    if col in out.columns:\n"
                "        out[col] = out[col].fillna(fallback_value)"
            ),
            provenance_fields=["fallback_values", "operators"],
            postconditions=["fallback values are applied only to contract target columns"],
        )
    )
    return registry


def _blocked(skeleton_id: str, reason: str, missing_fields: list[str] | None = None) -> dict[str, Any]:
    return {
        "skeleton_id": skeleton_id,
        "reason": reason,
        "missing_fields": missing_fields or [],
        "skeleton_blocked": True,
    }


def retrieve_skeletons(task_contract: TaskContract, output_contract: OutputContract, *, registry: OperatorRegistry | None = None) -> dict[str, Any]:
    registry = registry or default_operator_registry()
    selected: list[dict[str, Any]] = []
    blocked: list[dict[str, Any]] = []

    if output_contract.expected_columns:
        blocked.append(
            _blocked(
                "table.schema_project_exact",
                "Exact projection is enforced by GenerationConstraints/final assertions, not injected as a standalone skeleton.",
                [],
            )
        )
    else:
        blocked.append(_blocked("table.schema_project_exact", "OutputContract.expected_columns is missing", ["OutputContract.expected_columns"]))

    complete_joins = [contract for contract in task_contract.join_contracts if not contract.contract_ambiguous and contract.left_table and contract.right_table and contract.left_on and contract.right_on]
    ambiguous_joins = [contract for contract in task_contract.join_contracts if contract.contract_ambiguous or not (contract.left_table and contract.right_table and contract.left_on and contract.right_on)]
    for contract in complete_joins:
        skeleton = registry.get("table.left_preserve_join")
        selected.append(
            {
                "skeleton_id": skeleton.id,
                "reason": "JoinContract has tables, keys, and join type.",
                "required_slots": contract.model_dump(mode="json"),
                "code_template": skeleton.code_template,
                "postconditions": skeleton.postconditions,
            }
        )
    if ambiguous_joins:
        blocked.append(_blocked("table.left_preserve_join", "JoinContract slots are ambiguous or incomplete", ["left_table", "right_table", "left_on", "right_on"]))

    complete_aggs = [contract for contract in task_contract.aggregation_contracts if not contract.contract_ambiguous and contract.source_table and contract.groupby_keys and contract.aggregations]
    ambiguous_aggs = [contract for contract in task_contract.aggregation_contracts if contract.contract_ambiguous or not (contract.source_table and contract.groupby_keys and contract.aggregations)]
    for contract in complete_aggs:
        skeleton = registry.get("table.groupby_named_aggregation")
        selected.append(
            {
                "skeleton_id": skeleton.id,
                "reason": "AggregationContract has source table, group keys, and named aggregations.",
                "required_slots": contract.model_dump(mode="json"),
                "code_template": skeleton.code_template,
                "postconditions": skeleton.postconditions,
            }
        )
    if ambiguous_aggs:
        blocked.append(_blocked("table.groupby_named_aggregation", "AggregationContract grain or aggregation slots are ambiguous", ["source_table", "groupby_keys", "aggregations"]))

    sort_keys = output_contract.sort_keys or task_contract.sort_rules
    if sort_keys:
        skeleton = registry.get("table.sort_topk_before_projection")
        selected.append(
            {
                "skeleton_id": skeleton.id,
                "reason": "Public sort contract/rules are available.",
                "required_slots": {"sort_keys": sort_keys},
                "code_template": skeleton.code_template,
                "postconditions": skeleton.postconditions,
            }
        )

    for contract in task_contract.numeric_definition_contracts:
        if contract.contract_ambiguous or contract.contract_incomplete or not contract.method:
            blocked.append(_blocked("table.numeric_transform_zscore_minmax_ratio", "NumericDefinitionContract is ambiguous or lacks method", ["method", "parameters"]))
            continue
        skeleton = registry.get("table.numeric_transform_zscore_minmax_ratio")
        selected.append(
            {
                "skeleton_id": skeleton.id,
                "reason": "NumericDefinitionContract has method and parameters.",
                "required_slots": contract.model_dump(mode="json"),
                "code_template": skeleton.code_template,
                "postconditions": skeleton.postconditions,
            }
        )

    for contract in task_contract.fallback_contracts:
        if contract.contract_ambiguous or not contract.target_columns or contract.fallback_value in (None, ""):
            blocked.append(_blocked("table.fallback_fill_unknown", "FallbackContract lacks target columns or explicit fallback value", ["target_columns", "fallback_value"]))
            continue
        skeleton = registry.get("table.fallback_fill_unknown")
        selected.append(
            {
                "skeleton_id": skeleton.id,
                "reason": "FallbackContract has target columns and fallback value.",
                "required_slots": contract.model_dump(mode="json"),
                "code_template": skeleton.code_template,
                "postconditions": skeleton.postconditions,
            }
        )

    return {
        "selected": selected,
        "blocked": blocked,
        "skeleton_selected_count": len(selected),
        "skeleton_blocked_count": len(blocked),
        "skeleton_slot_missing_count": sum(len(item.get("missing_fields") or []) for item in blocked),
    }
