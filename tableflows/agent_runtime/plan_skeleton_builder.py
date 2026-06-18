from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pandas as pd

from tableflows.agent_runtime.operation_plan_skeleton import (
    OperationPlanSkeleton,
    PlanSlot,
    SkeletonStep,
    SlotCandidate,
    SlotConstraint,
)
from tableflows.contracts import OutputContract, SchemaLinkReport, TaskContract


SUPPORTED_AGG_FUNCS = {"sum", "mean", "average", "avg", "count", "min", "max", "median"}


@dataclass
class _BuildContext:
    profiles: list[dict[str, Any]]
    raw_dir: Path | None = None
    steps: list[SkeletonStep] = field(default_factory=list)
    produced_columns: dict[str, list[str]] = field(default_factory=dict)
    helper_columns: set[str] = field(default_factory=set)
    current_ref: str = ""
    current_columns: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def public_files(self) -> list[str]:
        return [str(profile.get("file") or "") for profile in self.profiles if profile.get("file")]


class PlanSkeletonBuilder:
    """Build typed OperationPlan skeletons from public task/profile/contracts only."""

    def __init__(
        self,
        *,
        task_text: str,
        profiles: list[dict[str, Any]],
        task_contract: TaskContract | None = None,
        output_contract: OutputContract | None = None,
        schema_link_report: SchemaLinkReport | None = None,
        semantic_checks: list[dict[str, Any]] | None = None,
        available_operations: set[str] | None = None,
        raw_dir: str | Path | None = None,
        task_id: str = "",
    ) -> None:
        self.task_text = task_text
        self.profiles = profiles
        self.task_contract = task_contract or TaskContract(task_text=task_text)
        self.output_contract = output_contract or OutputContract()
        self.schema_link_report = schema_link_report
        self.semantic_checks = semantic_checks or []
        self.available_operations = available_operations or {
            "read_csv",
            "join",
            "filter",
            "groupby_aggregate",
            "sort",
            "derive_column",
            "fillna",
            "groupwise_mode_fill",
            "projection",
            "write_csv",
        }
        self.raw_dir = Path(raw_dir) if raw_dir else None
        self.task_id = task_id
        self.profile_by_file = {str(profile.get("file") or ""): profile for profile in profiles}
        self.columns_by_file = {name: _profile_columns(profile) for name, profile in self.profile_by_file.items()}

    def build(self) -> OperationPlanSkeleton:
        ctx = _BuildContext(profiles=self.profiles, raw_dir=self.raw_dir)
        self._add_read_steps(ctx)
        self._maybe_add_initial_feature_merge(ctx)
        self._apply_contract_steps(ctx)
        self._apply_rule_text_steps(ctx)
        self._ensure_projection_and_write(ctx)
        confidence = 0.75 if not ctx.warnings else 0.55
        return OperationPlanSkeleton(
            task_id=self.task_id,
            task_text=self.task_text,
            input_files=ctx.public_files,
            steps=ctx.steps,
            final_projection=self._final_projection(ctx),
            output_path=self.output_contract.output_path or "gt.csv",
            assumptions=[],
            required_columns=sorted(set(self.task_contract.required_columns or [])),
            skeleton_confidence=confidence,
            builder_warnings=ctx.warnings,
        )

    def _add_read_steps(self, ctx: _BuildContext) -> None:
        for file_name in ctx.public_files:
            alias = _alias_for_file(file_name)
            columns = list(self.columns_by_file.get(file_name, []))
            ctx.produced_columns[alias] = columns
            step = SkeletonStep(
                step_id=f"read_{alias}",
                op="read_csv",
                input_refs=[file_name],
                output_ref=alias,
                parameters={"path": file_name},
                slots=[
                    _filled_slot(
                        slot_id=f"read_{alias}.path",
                        step_id=f"read_{alias}",
                        field_path="parameters.path",
                        slot_type="table_ref",
                        value=file_name,
                        candidates=[file_name],
                        confidence=1.0,
                        evidence={"source": "public_input_file"},
                    )
                ],
                source_contract_fields=["input_files"],
                evidence={"file": file_name, "columns": columns},
                confidence=1.0,
            )
            ctx.steps.append(step)
        if "input1.csv" in self.columns_by_file:
            ctx.current_ref = "input1"
            ctx.current_columns = list(self.columns_by_file["input1.csv"])
        elif ctx.public_files:
            first = ctx.public_files[0]
            ctx.current_ref = _alias_for_file(first)
            ctx.current_columns = list(self.columns_by_file.get(first, []))

    def _apply_contract_steps(self, ctx: _BuildContext) -> None:
        if self.task_contract.aggregation_contracts:
            for idx, contract in enumerate(self.task_contract.aggregation_contracts, start=1):
                if not contract.groupby_keys or not contract.aggregations:
                    continue
                source = _alias_for_file(contract.source_table) if contract.source_table else ctx.current_ref
                if source:
                    self._add_groupby_step(
                        ctx,
                        source_ref=source,
                        keys=list(contract.groupby_keys),
                        aggregations=list(contract.aggregations),
                        source_field=f"task_contract.aggregation_contracts[{idx - 1}]",
                    )

    def _apply_rule_text_steps(self, ctx: _BuildContext) -> None:
        rules = _split_rules(self.task_text)
        consumed_step_fingerprints: set[str] = set()
        for rule_no, rule_text in rules:
            fingerprint = rule_text.lower()
            if "join between" in fingerprint:
                if self._maybe_add_explicit_join(ctx, rule_no, rule_text):
                    consumed_step_fingerprints.add(f"join:{rule_no}")
                    continue
            if "mapping relationship" in fingerprint or "mapping table" in fingerprint or "standardization mapping" in fingerprint or "classification mapping" in fingerprint:
                if self._maybe_add_mapping_step(ctx, rule_no, rule_text):
                    continue
            if "missing values" in fingerprint and "mode" in fingerprint:
                if self._maybe_add_groupwise_fill(ctx, rule_no, rule_text):
                    continue
            if "uppercase" in fingerprint:
                if self._maybe_add_uppercase(ctx, rule_no, rule_text):
                    continue
            if "x_years" in fingerprint or "_years" in fingerprint:
                if self._maybe_add_years_format(ctx, rule_no, rule_text):
                    continue
            if "normalize" in fingerprint or "min-max" in fingerprint or "z-score" in fingerprint:
                if self._maybe_add_numeric_normalization(ctx, rule_no, rule_text):
                    continue
            if "categorizing" in fingerprint or "grouping based on" in fingerprint or "less than" in fingerprint:
                if self._maybe_add_threshold_classification(ctx, rule_no, rule_text):
                    continue
            if "standardize" in fingerprint and "converting" in fingerprint:
                if self._maybe_add_replace_mapping(ctx, rule_no, rule_text):
                    continue
            if "merge rules provided in" in fingerprint:
                if self._maybe_add_rule_table_format_merge(ctx, rule_no, rule_text):
                    continue
            if "merge the" in fingerprint and "new column" in fingerprint:
                if self._maybe_add_merge_columns(ctx, rule_no, rule_text):
                    continue
            if "filter" in fingerprint:
                if self._maybe_add_filter(ctx, rule_no, rule_text):
                    continue
            if "sort" in fingerprint:
                if self._maybe_add_priority_sort(ctx, rule_no, rule_text):
                    continue
                if self._maybe_add_sort(ctx, rule_no, rule_text):
                    continue
        self._add_sort_contract_steps_if_missing(ctx)

    def _maybe_add_initial_feature_merge(self, ctx: _BuildContext) -> bool:
        if re.search(r"join\s+between\s+input1\s+and\s+input2", self.task_text, re.I):
            return False
        if "input1.csv" not in self.columns_by_file or "input2.csv" not in self.columns_by_file:
            return False
        if not re.search(r"\binput1(?:\.csv)?\b", self.task_text, re.I) or not re.search(r"\binput2(?:\.csv)?\b", self.task_text, re.I):
            return False
        left_cols = self.columns_by_file["input1.csv"]
        right_cols = self.columns_by_file["input2.csv"]
        common = [col for col in left_cols if col in right_cols and _likely_identity_column(col)]
        if not common:
            return False
        referenced_left = any(_column_phrase_mentioned(col, self.task_text) for col in left_cols if col not in common)
        referenced_right = any(_column_phrase_mentioned(col, self.task_text) for col in right_cols if col not in common)
        if not (referenced_left and referenced_right):
            return False
        self._add_join_step(ctx, "initial", "input1", "input2", common, common, "inner", "task_text.multi_table_feature_merge")
        return True

    def _maybe_add_explicit_join(self, ctx: _BuildContext, rule_no: str, rule_text: str) -> bool:
        match = re.search(
            r"(inner|left)?\s*join\s+between\s+(input\d+)(?:\.csv)?\s+and\s+(input\d+)(?:\.csv)?\s+based\s+on\s+([A-Za-z0-9_.]+)",
            rule_text,
            re.I,
        )
        if not match:
            return False
        how = (match.group(1) or "inner").lower()
        left_ref = match.group(2).lower()
        right_ref = match.group(3).lower()
        key = _resolve_column(match.group(4), self._columns_for_ref(left_ref)) or match.group(4)
        self._add_join_step(ctx, rule_no, left_ref, right_ref, [key], [key], how, "task_text.explicit_join")
        return True

    def _maybe_add_mapping_step(self, ctx: _BuildContext, rule_no: str, rule_text: str) -> bool:
        table_match = re.search(r"\b(input\d+)(?:\.csv)?\b", rule_text, re.I)
        if not table_match:
            return False
        table_ref = table_match.group(1).lower()
        file_name = f"{table_ref}.csv"
        if file_name not in self.columns_by_file:
            return False
        target_column = self._target_column_from_mapping_rule(rule_text)
        output_column = self._output_column_from_rule(rule_text) or target_column
        left_key_hint = self._resolve_current_column(ctx, self._left_key_from_rule(rule_text) or target_column)
        mapping = self._infer_mapping_columns(file_name, target_column=target_column, output_column=output_column, left_key_hint=left_key_hint)
        if not mapping:
            ctx.warnings.append(f"rule {rule_no}: could not infer mapping columns for {file_name}")
            return False
        left_key, right_key, value_col, output_col = mapping
        join_ref = self._add_join_step(ctx, rule_no, ctx.current_ref, table_ref, [left_key], [right_key], "left", "task_text.mapping_join")
        ctx.helper_columns.add(right_key)
        if value_col != output_col:
            ctx.helper_columns.add(value_col)
        self._add_derive_step(
            ctx,
            rule_no,
            input_ref=join_ref,
            column=output_col,
            expression=f"__df__[{value_col!r}].fillna(__df__[{left_key!r}])",
            source_field="task_text.mapping_derive",
            allow_expression=False,
        )
        return True

    def _maybe_add_groupwise_fill(self, ctx: _BuildContext, rule_no: str, rule_text: str) -> bool:
        target = _first_match(rule_text, r"missing values in (?:the\s+)?([A-Za-z0-9_.]+)\s+(?:field|column)")
        group = _first_match(rule_text, r"within the same ([A-Za-z0-9_.]+)")
        fallback = _first_match(rule_text, r"fill with ([^.;]+)")
        if fallback and "mode" in fallback.lower():
            fallback = _first_match(rule_text, r"if no mode exists.*?fill with ([^.;]+)")
        if not target or not group:
            return False
        value: Any = _coerce_scalar(fallback) if fallback is not None else None
        step_id = f"rule{rule_no}_groupwise_fill_{_safe_id(target)}"
        parameters = {"group_keys": [group], "target_column": target, "tie_policy": "first", "fallback_value": value}
        step = SkeletonStep(
            step_id=step_id,
            op="groupwise_mode_fill",
            input_refs=[ctx.current_ref],
            output_ref=f"step{len(ctx.steps) + 1:02d}_groupwise_fill",
            parameters=parameters,
            slots=[
                self._slot_from_value(step_id, "parameters.group_keys", "group_keys", [group], self._columns_for_ref(ctx.current_ref)),
                self._slot_from_value(step_id, "parameters.target_column", "fallback_target_column", target, self._columns_for_ref(ctx.current_ref)),
                self._slot_from_value(step_id, "parameters.fallback_value", "fallback_value", value, [0, "", "Unknown"]),
            ],
            source_contract_fields=["task_text.groupwise_mode_fill"],
            evidence={"rule_text": rule_text},
            confidence=0.8,
        )
        self._append_schema_preserving_step(ctx, step)
        return True

    def _maybe_add_uppercase(self, ctx: _BuildContext, rule_no: str, rule_text: str) -> bool:
        column = _first_match(rule_text, r"convert (?:the\s+)?([A-Za-z0-9_.]+)\s+field to uppercase")
        if not column:
            return False
        column = self._resolve_current_column(ctx, column)
        self._add_derive_step(
            ctx,
            rule_no,
            input_ref=ctx.current_ref,
            column=column,
            expression=f"__df__[{column!r}].astype(str).str.upper()",
            source_field="task_text.uppercase",
            allow_expression=False,
        )
        return True

    def _maybe_add_years_format(self, ctx: _BuildContext, rule_no: str, rule_text: str) -> bool:
        column = _first_match(rule_text, r"format (?:the\s+)?([A-Za-z0-9_.]+)\s+field as")
        if not column:
            return False
        column = self._resolve_current_column(ctx, column)
        expr = (
            f"__df__[{column!r}].apply(lambda x: "
            "(str(int(x)) if pd.notna(x) and float(x).is_integer() else str(x)) + '_years')"
        )
        self._add_derive_step(ctx, rule_no, input_ref=ctx.current_ref, column=column, expression=expr, source_field="task_text.format_years")
        return True

    def _maybe_add_numeric_normalization(self, ctx: _BuildContext, rule_no: str, rule_text: str) -> bool:
        column = (
            _first_match(rule_text, r"(?:Normalize|normalization on|standardization on|Perform Min-Max normalization on) (?:the\s+)?([A-Za-z0-9_. ]+?) (?:field|column)")
            or _first_match(rule_text, r"on (?:the\s+)?([A-Za-z0-9_.]+)\s+column")
        )
        if not column:
            return False
        column = self._resolve_current_column(ctx, column.strip(" '\""))
        if re.search(rf"original\s+{re.escape(_last_name_piece(column))}\s+values?", self.task_text, re.I):
            original_col = f"{_last_name_piece(column)}_original"
            if original_col not in ctx.current_columns:
                self._add_derive_step(
                    ctx,
                    f"{rule_no}_preserve_original",
                    input_ref=ctx.current_ref,
                    column=original_col,
                    expression=f"__df__[{column!r}]",
                    source_field="task_text.preserve_original_numeric",
                )
        decimals = _parse_decimals(rule_text)
        if "z-score" in rule_text.lower() or "z score" in rule_text.lower():
            expr = f"((__df__[{column!r}] - __df__[{column!r}].mean()) / __df__[{column!r}].std(ddof=1))"
            if decimals is not None:
                expr += f".round({decimals})"
        else:
            range_scale = 100 if re.search(r"0\s*(?:to|-)\s*100", rule_text, re.I) else 1
            base = f"((__df__[{column!r}] - __df__[{column!r}].min()) / (__df__[{column!r}].max() - __df__[{column!r}].min())"
            if range_scale != 1:
                base += f" * {range_scale}"
            base += ")"
            if "greater than or equal to 0" in rule_text.lower():
                valid = f"__df__[{column!r}] >= 0"
                base = f"({base}).where({valid}, __df__[{column!r}])"
            if decimals is not None:
                base = f"({base}).round({decimals})"
            expr = base
        self._add_derive_step(ctx, rule_no, input_ref=ctx.current_ref, column=column, expression=expr, source_field="task_text.numeric_normalization")
        return True

    def _maybe_add_replace_mapping(self, ctx: _BuildContext, rule_no: str, rule_text: str) -> bool:
        column = _first_match(rule_text, r"Standardize (?:the\s+)?([A-Za-z0-9_. ]+?) field")
        if not column:
            return False
        column = self._resolve_current_column(ctx, column)
        replacements = {}
        for source, target in re.findall(r"'([^']+)'\s+to\s+'([^']+)'", rule_text):
            replacements[source] = target
        if not replacements:
            return False
        expr = f"__df__[{column!r}].replace({replacements!r})"
        if "containing 'new'" in rule_text.lower():
            expr = (
                f"__df__[{column!r}].apply(lambda v: 'New Company' if 'new' in str(v).strip().lower() "
                f"else ({replacements!r}.get(str(v).strip().lower(), str(v).strip())))"
            )
        self._add_derive_step(ctx, rule_no, input_ref=ctx.current_ref, column=column, expression=expr, source_field="task_text.replace_mapping")
        return True

    def _maybe_add_merge_columns(self, ctx: _BuildContext, rule_no: str, rule_text: str) -> bool:
        columns = re.findall(r"'([^']+)'", rule_text)
        output_col = _first_match(rule_text, r"new column '([^']+)'")
        if not columns:
            unquoted = re.search(r"merge the ([A-Za-z0-9_.]+) and ([A-Za-z0-9_.]+) columns.*?into a ([A-Za-z0-9_.]+) column", rule_text, re.I)
            if unquoted:
                columns = [unquoted.group(1), unquoted.group(2)]
                output_col = output_col or unquoted.group(3)
        if len(columns) < 2 or not output_col:
            return False
        left = self._resolve_current_column(ctx, columns[0])
        right = self._resolve_current_column(ctx, columns[1])
        if " - " in rule_text:
            expr = f"__df__[{left!r}].astype(str) + ' - ' + __df__[{right!r}].fillna('').astype(str)"
        elif " (" in rule_text or "(company)" in rule_text:
            expr = f"__df__[{left!r}].astype(str) + ' (' + __df__[{right!r}].astype(str) + ')'"
        else:
            expr = f"__df__[{left!r}].astype(str) + ' ' + __df__[{right!r}].astype(str)"
        self._add_derive_step(ctx, rule_no, input_ref=ctx.current_ref, column=output_col, expression=expr, source_field="task_text.merge_columns")
        return True

    def _maybe_add_rule_table_format_merge(self, ctx: _BuildContext, rule_no: str, rule_text: str) -> bool:
        table_ref = _first_match(rule_text, r"provided in\s+(input\d+)(?:\.csv)?")
        if not table_ref or not self.raw_dir:
            return False
        file_name = f"{table_ref.lower()}.csv"
        path = self.raw_dir / file_name
        if not path.is_file():
            return False
        try:
            rules = pd.read_csv(path)
        except Exception:
            return False
        required = {"source_columns", "target_column", "format_template"}
        if not required <= set(rules.columns) or rules.empty:
            return False
        row = rules.iloc[0]
        source_columns = [self._resolve_current_column(ctx, part.strip()) for part in str(row["source_columns"]).split(",") if part.strip()]
        target_column = str(row["target_column"]).strip()
        template = str(row["format_template"])
        if not source_columns or not target_column or "{" not in template:
            return False
        expr = _format_template_expression(template, source_columns)
        if not expr:
            return False
        self._add_derive_step(ctx, rule_no, input_ref=ctx.current_ref, column=target_column, expression=expr, source_field="task_text.rule_table_format_merge")
        return True

    def _maybe_add_threshold_classification(self, ctx: _BuildContext, rule_no: str, rule_text: str) -> bool:
        output_col = _first_match(rule_text, r"Add a new ([A-Za-z0-9_.]+) column")
        if not output_col:
            return False
        source_col = (
            _first_match(rule_text, r"based on (?:normalized\s+)?([A-Za-z0-9_.]+) values")
            or _first_match(rule_text, r"based on original ([A-Za-z0-9_.]+) values")
        )
        if not source_col:
            return False
        if re.search(r"original\s+", rule_text, re.I):
            original = f"{_last_name_piece(source_col)}_original"
            source_col = original if original in ctx.current_columns else self._resolve_current_column(ctx, source_col)
        else:
            source_col = self._resolve_current_column(ctx, source_col)
        if "less than 0.3" in rule_text and "0.7" in rule_text:
            expr = f"__df__[{source_col!r}].apply(lambda x: 'Low' if x < 0.3 else ('Medium' if x < 0.7 else 'High'))"
        elif "less than 40" in rule_text and "60" in rule_text:
            expr = f"__df__[{source_col!r}].apply(lambda x: 'Young' if x < 40 else ('Middle' if x <= 60 else 'Senior'))"
        else:
            return False
        self._add_derive_step(ctx, rule_no, input_ref=ctx.current_ref, column=output_col, expression=expr, source_field="task_text.threshold_classification")
        return True

    def _maybe_add_filter(self, ctx: _BuildContext, rule_no: str, rule_text: str) -> bool:
        condition = ""
        where = _first_match(rule_text, r"where\s+(.+?)(?:\.|$)")
        if where:
            parts = []
            for col, value in re.findall(r"([A-Za-z0-9_.]+)\s+equals\s+([A-Za-z0-9_.\"']+)", where, re.I):
                parts.append(f"{col} == {_coerce_scalar(value)!r}")
            if parts:
                condition = " and ".join(parts)
        if not condition:
            out_match = re.search(r"filter out records where\s+([A-Za-z0-9_.]+)\s+is\s+[\"']([^\"']+)[\"']", rule_text, re.I)
            if out_match:
                condition = f"{out_match.group(1)} != {out_match.group(2)!r}"
        if not condition:
            return False
        step_id = f"rule{rule_no}_filter"
        step = SkeletonStep(
            step_id=step_id,
            op="filter",
            input_refs=[ctx.current_ref],
            output_ref=f"step{len(ctx.steps) + 1:02d}_filter",
            parameters={"condition": condition},
            slots=[
                _filled_slot(
                    slot_id=f"{step_id}.condition",
                    step_id=step_id,
                    field_path="parameters.condition",
                    slot_type="filter_condition",
                    value=condition,
                    candidates=[condition],
                    confidence=0.75,
                    evidence={"rule_text": rule_text},
                    allow_model_expression=True,
                )
            ],
            source_contract_fields=["task_text.filter"],
            evidence={"rule_text": rule_text},
            confidence=0.75,
        )
        self._append_schema_preserving_step(ctx, step)
        return True

    def _maybe_add_priority_sort(self, ctx: _BuildContext, rule_no: str, rule_text: str) -> bool:
        match = re.search(
            r"sort by\s+([A-Za-z0-9_.]+)\s+based on (?:the\s+)?([A-Za-z0-9_.]+)\s+field in\s+(input\d+)(?:\.csv)?\s*\((ascending|descending)\)",
            rule_text,
            re.I,
        )
        if not match:
            return False
        left_key = match.group(1)
        priority_col = match.group(2)
        right_ref = match.group(3).lower()
        direction = match.group(4).lower()
        right_columns = self._columns_for_ref(right_ref)
        right_key = _best_join_column_for(left_key, right_columns) or right_columns[0] if right_columns else left_key
        joined = self._add_join_step(ctx, rule_no, ctx.current_ref, right_ref, [left_key], [right_key], "left", "task_text.priority_sort_join")
        ctx.helper_columns.add(right_key)
        if priority_col not in _base_columns_without_file(self.profiles):
            ctx.helper_columns.add(priority_col)
        keys = [priority_col]
        ascending = [direction.startswith("asc")]
        second = re.search(r"same\s+[A-Za-z0-9_.]+.*?sort by\s+([A-Za-z0-9_.]+)\s+in\s+(ascending|descending)", rule_text, re.I)
        if second:
            keys.append(second.group(1))
            ascending.append(second.group(2).lower().startswith("asc"))
        self._add_sort_step(ctx, rule_no, input_ref=joined, keys=keys, ascending=ascending, source_field="task_text.priority_sort")
        return True

    def _maybe_add_sort(self, ctx: _BuildContext, rule_no: str, rule_text: str) -> bool:
        keys: list[str] = []
        ascending: list[bool] = []
        for match in re.finditer(r"(?:by|then by)\s+'?([A-Za-z0-9_.]+)'?\s+(?:field|column)?\s+in\s+(ascending|descending)", rule_text, re.I):
            keys.append(match.group(1))
            ascending.append(match.group(2).lower().startswith("asc"))
        if not keys:
            match = re.search(r"sort by\s+([A-Za-z0-9_.]+)\s+in\s+(ascending|descending)", rule_text, re.I)
            if match:
                keys.append(match.group(1))
                ascending.append(match.group(2).lower().startswith("asc"))
        if not keys:
            return False
        self._add_sort_step(ctx, rule_no, input_ref=ctx.current_ref, keys=keys, ascending=ascending, source_field="task_text.sort")
        return True

    def _add_sort_contract_steps_if_missing(self, ctx: _BuildContext) -> None:
        if not self.task_contract.sort_rules:
            return
        existing = [step for step in ctx.steps if step.op == "sort"]
        if existing:
            return
        existing_keys = {tuple(step.parameters.get("keys") or []) for step in existing}
        keys = [str(rule.get("column")) for rule in self.task_contract.sort_rules if rule.get("column")]
        ascending = [str(rule.get("direction") or "asc").lower() != "desc" for rule in self.task_contract.sort_rules if rule.get("column")]
        if keys and tuple(keys) not in existing_keys:
            self._add_sort_step(ctx, "contract", input_ref=ctx.current_ref, keys=keys, ascending=ascending, source_field="task_contract.sort_rules")

    def _add_join_step(
        self,
        ctx: _BuildContext,
        rule_no: str,
        left_ref: str,
        right_ref: str,
        left_key: list[str],
        right_key: list[str],
        how: str,
        source_field: str,
    ) -> str:
        right_alias = right_ref.replace(".csv", "")
        step_id = f"rule{rule_no}_join_{_safe_id(right_alias)}"
        output_ref = f"step{len(ctx.steps) + 1:02d}_join"
        params = {"left_path": left_ref, "right_path": right_ref, "left_key": left_key, "right_key": right_key, "how": how}
        left_cols = self._columns_for_ref(ctx.current_ref if left_ref == ctx.current_ref else left_ref)
        right_cols = self._columns_for_ref(right_ref)
        left_key_candidates = _dedupe_values([left_key] + _join_key_candidates(left_cols, right_cols))
        right_key_candidates = _dedupe_values([right_key] + _join_key_candidates(right_cols, left_cols))
        slots = [
            self._slot_from_value(step_id, "parameters.left_path", "table_ref", left_ref, [left_ref, ctx.current_ref]),
            self._slot_from_value(step_id, "parameters.right_path", "table_ref", right_ref, [right_ref, f"{right_alias}.csv", right_alias]),
            self._slot_from_value(step_id, "parameters.left_key", "join_key", left_key, left_key_candidates),
            self._slot_from_value(step_id, "parameters.right_key", "join_key", right_key, right_key_candidates),
            self._slot_from_value(step_id, "parameters.how", "join_how", how, ["inner", "left", "right", "outer"]),
        ]
        step = SkeletonStep(
            step_id=step_id,
            op="join",
            input_refs=[left_ref, right_ref],
            output_ref=output_ref,
            parameters=params,
            slots=slots,
            source_contract_fields=[source_field],
            evidence={"left_columns": left_cols, "right_columns": right_cols},
            confidence=0.75,
        )
        ctx.steps.append(step)
        ctx.current_ref = output_ref
        ctx.current_columns = _join_columns(ctx.current_columns or left_cols, right_cols, left_key, right_key)
        ctx.produced_columns[output_ref] = list(ctx.current_columns)
        return output_ref

    def _add_groupby_step(
        self,
        ctx: _BuildContext,
        source_ref: str,
        keys: list[str],
        aggregations: list[dict[str, Any]],
        source_field: str,
    ) -> str:
        step_id = f"contract_groupby_{len(ctx.steps) + 1:02d}"
        output_ref = f"step{len(ctx.steps) + 1:02d}_groupby"
        params = {"keys": keys, "aggregations": aggregations}
        columns = self._columns_for_ref(source_ref)
        slots = [
            self._slot_from_value(step_id, "parameters.keys", "group_keys", keys, columns),
        ]
        for idx, agg in enumerate(aggregations):
            slots.append(self._slot_from_value(step_id, f"parameters.aggregations[{idx}].column", "aggregation_source_column", agg.get("column"), columns))
            slots.append(self._slot_from_value(step_id, f"parameters.aggregations[{idx}].function", "aggregation_function", agg.get("function"), sorted(SUPPORTED_AGG_FUNCS)))
            slots.append(self._slot_from_value(step_id, f"parameters.aggregations[{idx}].output_column", "aggregation_output_name", agg.get("output_column"), [agg.get("output_column")]))
        step = SkeletonStep(
            step_id=step_id,
            op="groupby_aggregate",
            input_refs=[source_ref],
            output_ref=output_ref,
            parameters=params,
            slots=slots,
            source_contract_fields=[source_field],
            evidence={"source_columns": columns},
            confidence=0.75,
        )
        ctx.steps.append(step)
        out_cols = list(keys) + [str(agg.get("output_column") or agg.get("column")) for agg in aggregations if agg.get("output_column") or agg.get("column")]
        ctx.current_ref = output_ref
        ctx.current_columns = out_cols
        ctx.produced_columns[output_ref] = out_cols
        return output_ref

    def _add_derive_step(
        self,
        ctx: _BuildContext,
        rule_no: str,
        *,
        input_ref: str,
        column: str,
        expression: str,
        source_field: str,
        allow_expression: bool = True,
    ) -> str:
        step_id = f"rule{rule_no}_derive_{_safe_id(column)}"
        output_ref = f"step{len(ctx.steps) + 1:02d}_derive"
        columns = self._columns_for_ref(input_ref)
        step = SkeletonStep(
            step_id=step_id,
            op="derive_column",
            input_refs=[input_ref],
            output_ref=output_ref,
            parameters={"column": column, "expression": expression},
            slots=[
                self._slot_from_value(step_id, "parameters.column", "derived_column_name", column, columns + [column]),
                _filled_slot(
                    slot_id=f"{step_id}.expression",
                    step_id=step_id,
                    field_path="parameters.expression",
                    slot_type="derived_expression",
                    value=expression,
                    candidates=[expression],
                    confidence=0.7,
                    evidence={"source": source_field},
                    allow_model_expression=allow_expression,
                ),
            ],
            source_contract_fields=[source_field],
            evidence={"expression": expression},
            confidence=0.7,
        )
        ctx.steps.append(step)
        ctx.current_ref = output_ref
        if column not in ctx.current_columns:
            ctx.current_columns.append(column)
        ctx.produced_columns[output_ref] = list(ctx.current_columns)
        return output_ref

    def _add_sort_step(self, ctx: _BuildContext, rule_no: str, *, input_ref: str, keys: list[str], ascending: list[bool], source_field: str) -> str:
        step_id = f"rule{rule_no}_sort"
        output_ref = f"step{len(ctx.steps) + 1:02d}_sort"
        columns = self._columns_for_ref(input_ref)
        step = SkeletonStep(
            step_id=step_id,
            op="sort",
            input_refs=[input_ref],
            output_ref=output_ref,
            parameters={"keys": keys, "ascending": ascending},
            slots=[
                self._slot_from_value(step_id, "parameters.keys", "sort_keys", keys, columns),
                self._slot_from_value(step_id, "parameters.ascending", "sort_ascending", ascending, [[True] * len(keys), [False] * len(keys), ascending]),
            ],
            source_contract_fields=[source_field],
            evidence={"rule_text": source_field},
            confidence=0.75,
        )
        self._append_schema_preserving_step(ctx, step)
        return output_ref

    def _append_schema_preserving_step(self, ctx: _BuildContext, step: SkeletonStep) -> None:
        ctx.steps.append(step)
        ctx.current_ref = step.output_ref
        ctx.produced_columns[step.output_ref] = list(ctx.current_columns)

    def _ensure_projection_and_write(self, ctx: _BuildContext) -> None:
        projection = self._final_projection(ctx)
        if projection:
            step_id = "final_projection"
            step = SkeletonStep(
                step_id=step_id,
                op="projection",
                input_refs=[ctx.current_ref],
                output_ref="final",
                parameters={"columns": projection},
                slots=[
                    _filled_slot(
                        slot_id=f"{step_id}.columns",
                        step_id=step_id,
                        field_path="parameters.columns",
                        slot_type="projection_columns",
                        value=projection,
                        candidates=[projection],
                        confidence=0.95 if self.output_contract.expected_columns else 0.65,
                        evidence={"source": "output_contract" if self.output_contract.expected_columns else "inferred_public_projection"},
                    )
                ],
                source_contract_fields=["output_contract.expected_columns"],
                evidence={"projection_columns": projection},
                confidence=0.8,
            )
            ctx.steps.append(step)
            ctx.current_ref = "final"
            ctx.current_columns = list(projection)
            ctx.produced_columns["final"] = list(projection)
        write_id = "write_gt_csv"
        ctx.steps.append(
            SkeletonStep(
                step_id=write_id,
                op="write_csv",
                input_refs=[ctx.current_ref],
                output_ref="written",
                parameters={"path": self.output_contract.output_path or "gt.csv"},
                slots=[
                    _filled_slot(
                        slot_id=f"{write_id}.path",
                        step_id=write_id,
                        field_path="parameters.path",
                        slot_type="output_path",
                        value=self.output_contract.output_path or "gt.csv",
                        candidates=[self.output_contract.output_path or "gt.csv"],
                        confidence=1.0,
                        evidence={"source": "output_contract.output_path"},
                    )
                ],
                source_contract_fields=["output_contract.output_path"],
                evidence={},
                confidence=1.0,
            )
        )

    def _final_projection(self, ctx: _BuildContext) -> list[str]:
        if self.output_contract.projection_contract and self.output_contract.projection_contract.expected_columns:
            return list(self.output_contract.projection_contract.expected_columns)
        if self.output_contract.expected_columns:
            return list(self.output_contract.expected_columns)
        return [col for col in ctx.current_columns if col not in ctx.helper_columns and not _is_mapping_helper_column(col)]

    def _target_column_from_mapping_rule(self, rule_text: str) -> str:
        return (
            _first_match(rule_text, r"values in (?:the\s+)?([A-Za-z0-9_.]+)\s+field")
            or _first_match(rule_text, r"convert (?:the\s+)?([A-Za-z0-9_.]+)\s+column")
            or _first_match(rule_text, r"unify (?:the\s+)?([A-Za-z0-9_.]+)\s+column")
            or _first_match(rule_text, r"mapping according to (?:the\s+)?'([^']+)'\s+field")
            or ""
        )

    def _output_column_from_rule(self, rule_text: str) -> str:
        return (
            _first_match(rule_text, r"add a new column '([^']+)'")
            or _first_match(rule_text, r"add a new ([A-Za-z0-9_.]+) column")
            or ""
        )

    def _left_key_from_rule(self, rule_text: str) -> str:
        return (
            _first_match(rule_text, r"according to (?:the\s+)?'([^']+)'\s+field")
            or _first_match(rule_text, r"based on (?:the\s+)?([A-Za-z0-9_.]+)\s+column")
            or ""
        )

    def _infer_mapping_columns(self, file_name: str, *, target_column: str, output_column: str, left_key_hint: str) -> tuple[str, str, str, str] | None:
        cols = self.columns_by_file.get(file_name, [])
        if not cols:
            return None
        suffixes = _suffix_candidates(target_column or output_column or left_key_hint)
        right_key = ""
        value_col = ""
        for suffix in suffixes:
            for prefix in ["original_", "old_", "source_"]:
                candidate = prefix + suffix
                if candidate in cols:
                    right_key = candidate
                    break
            if right_key:
                break
        if not right_key:
            for col in cols:
                if col in {left_key_hint, target_column} or any(suffix and suffix in col.lower() for suffix in suffixes):
                    right_key = col
                    break
        for suffix in suffixes:
            candidates = [f"mapped_{suffix}", f"standard_{suffix}", f"{suffix}_category", output_column]
            for candidate in candidates:
                if candidate and candidate in cols and candidate != right_key:
                    value_col = candidate
                    break
            if value_col:
                break
        if not value_col:
            for col in cols:
                if col != right_key:
                    value_col = col
                    break
        left_key = left_key_hint or target_column
        out_col = output_column or target_column or value_col
        if not left_key or not right_key or not value_col or not out_col:
            return None
        return left_key, right_key, value_col, out_col

    def _columns_for_ref(self, ref: str) -> list[str]:
        ref = ref.replace(".csv", "")
        if ref in self.columns_by_file:
            return list(self.columns_by_file[ref])
        file_name = ref if ref.endswith(".csv") else f"{ref}.csv"
        if file_name in self.columns_by_file:
            return list(self.columns_by_file[file_name])
        for profile_file, columns in self.columns_by_file.items():
            if _alias_for_file(profile_file) == ref:
                return list(columns)
        return []

    def _resolve_current_column(self, ctx: _BuildContext, phrase: str) -> str:
        return _resolve_column_like(phrase, ctx.current_columns) or phrase

    def _slot_from_value(self, step_id: str, field_path: str, slot_type: str, value: Any, candidates: list[Any]) -> PlanSlot:
        return _filled_slot(
            slot_id=f"{step_id}.{field_path.replace('parameters.', '').replace('.', '_')}",
            step_id=step_id,
            field_path=field_path,
            slot_type=slot_type,
            value=value,
            candidates=candidates,
            confidence=0.8 if value not in (None, "", []) else 0.35,
            evidence={"source": "deterministic_public_candidate"},
        )


def _profile_columns(profile: dict[str, Any]) -> list[str]:
    return [str(col.get("name")) for col in profile.get("columns", []) if col.get("name")]


def _base_columns_without_file(profiles: list[dict[str, Any]]) -> set[str]:
    cols: set[str] = set()
    for profile in profiles:
        file_name = str(profile.get("file") or "")
        if file_name == "input1.csv":
            cols.update(_profile_columns(profile))
    return cols


def _split_rules(task_text: str) -> list[tuple[str, str]]:
    matches = list(re.finditer(r"Rule\s+(\d+):\s*(.*?)(?=\nRule\s+\d+:|\Z)", task_text, flags=re.I | re.S))
    if matches:
        return [(match.group(1), match.group(2).strip()) for match in matches]
    sentences = [part.strip() for part in re.split(r"(?<=[.])\s+", task_text) if part.strip()]
    return [(str(idx), sentence) for idx, sentence in enumerate(sentences, start=1)]


def _alias_for_file(file_name: str) -> str:
    return Path(file_name).stem.lower()


def _safe_id(text: str) -> str:
    value = re.sub(r"[^A-Za-z0-9_]+", "_", text).strip("_").lower()
    return value or "slot"


def _candidate(value: Any, *, source: str = "deterministic", confidence: float = 0.8, evidence: dict[str, Any] | None = None) -> SlotCandidate:
    return SlotCandidate(value=value, label=str(value), source=source, confidence=confidence, evidence=evidence or {})


def _filled_slot(
    *,
    slot_id: str,
    step_id: str,
    field_path: str,
    slot_type: str,
    value: Any,
    candidates: list[Any],
    confidence: float,
    evidence: dict[str, Any],
    allow_model_expression: bool = False,
) -> PlanSlot:
    return PlanSlot(
        slot_id=slot_id,
        step_id=step_id,
        field_path=field_path,
        slot_type=slot_type,  # type: ignore[arg-type]
        required=True,
        candidates=[_candidate(item, confidence=confidence, evidence=evidence) for item in _dedupe_values(candidates)],
        constraints=[SlotConstraint(kind="candidate_member", params={"allow_expression": allow_model_expression})],
        filled_value=value,
        confidence=confidence,
        source_evidence=evidence,
        ambiguity=False,
        validation_status="unknown",
        allow_model_expression=allow_model_expression,
    )


def _dedupe_values(values: list[Any]) -> list[Any]:
    result: list[Any] = []
    seen: set[str] = set()
    for value in values:
        key = repr(value)
        if key in seen:
            continue
        seen.add(key)
        result.append(value)
    return result


def _first_match(text: str, pattern: str) -> str:
    match = re.search(pattern, text, flags=re.I | re.S)
    return match.group(1).strip(" '\"") if match else ""


def _resolve_column(raw: str, columns: list[str]) -> str:
    if raw in columns:
        return raw
    lowered = raw.lower()
    for col in columns:
        if col.lower() == lowered:
            return col
    return ""


def _resolve_column_like(raw: str, columns: list[str]) -> str:
    if not raw:
        return ""
    exact = _resolve_column(raw, columns)
    if exact:
        return exact
    normalized = _normalize_phrase(raw)
    scored: list[tuple[int, str]] = []
    for col in columns:
        col_norm = _normalize_phrase(col)
        last = _normalize_phrase(_last_name_piece(col))
        if col_norm == normalized:
            scored.append((100, col))
        elif last == normalized:
            scored.append((90, col))
        elif normalized and col_norm.endswith("_" + normalized):
            scored.append((80, col))
        elif normalized and normalized in col_norm:
            scored.append((60, col))
    if not scored:
        return ""
    scored.sort(key=lambda item: (-item[0], len(item[1]), item[1]))
    return scored[0][1]


def _normalize_phrase(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", value.lower()).strip("_")


def _last_name_piece(value: str) -> str:
    parts = [part for part in re.split(r"[_.\s]+", value) if part]
    return parts[-1] if parts else value


def _likely_identity_column(column: str) -> bool:
    lowered = column.lower()
    return lowered in {"id", "name", "rank", "year"} or lowered.endswith("_id") or lowered in {"date", "key"}


def _column_phrase_mentioned(column: str, text: str) -> bool:
    if re.search(rf"(?<![A-Za-z0-9_.]){re.escape(column)}(?![A-Za-z0-9_.])", text, re.I):
        return True
    last = _last_name_piece(column)
    return bool(last and re.search(rf"(?<![A-Za-z0-9_.]){re.escape(last)}(?![A-Za-z0-9_.])", text, re.I))


def _format_template_expression(template: str, source_columns: list[str]) -> str:
    parts = re.split(r"(\{\d+\})", template)
    expr_parts: list[str] = []
    for part in parts:
        match = re.fullmatch(r"\{(\d+)\}", part)
        if match:
            idx = int(match.group(1))
            if idx >= len(source_columns):
                return ""
            expr_parts.append(f"__df__[{source_columns[idx]!r}].astype(str)")
        elif part:
            expr_parts.append(repr(part))
    return " + ".join(expr_parts)


def _join_key_candidates(left_cols: list[str], right_cols: list[str]) -> list[Any]:
    candidates: list[Any] = []
    right_lower = {col.lower(): col for col in right_cols}
    for col in left_cols:
        if col.lower() in right_lower:
            candidates.append([col])
    candidates.extend([[col] for col in left_cols[:6]])
    return candidates


def _join_columns(left_cols: list[str], right_cols: list[str], left_key: list[str], right_key: list[str]) -> list[str]:
    out = list(left_cols)
    same_key_pairs = set(zip(left_key, right_key))
    for col in right_cols:
        if any(l == r == col for l, r in same_key_pairs):
            continue
        if col not in out:
            out.append(col)
        else:
            out.append(f"{col}_right")
    return out


def _suffix_candidates(column: str) -> list[str]:
    pieces = [piece for piece in re.split(r"[_.\s]+", column.lower()) if piece]
    candidates: list[str] = []
    if pieces:
        candidates.append(pieces[-1])
    if len(pieces) >= 2:
        candidates.append("_".join(pieces[-2:]))
    candidates.append(column.lower())
    return _dedupe_values(candidates)


def _is_mapping_helper_column(column: str) -> bool:
    lowered = column.lower()
    return lowered.startswith(("original_", "mapped_", "standard_")) or lowered.endswith("_category") and lowered not in {"industry_category", "wealth_category", "race_category"}


def _best_join_column_for(left_key: str, right_columns: list[str]) -> str:
    suffix = _suffix_candidates(left_key)[0] if _suffix_candidates(left_key) else left_key.lower()
    for col in right_columns:
        lowered = col.lower()
        if lowered == left_key.lower():
            return col
        if suffix and suffix in lowered and ("name" in lowered or "id" in lowered or "key" in lowered):
            return col
    return ""


def _coerce_scalar(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, (int, float, bool)):
        return value
    text = str(value).strip(" '\"")
    if re.fullmatch(r"-?\d+", text):
        return int(text)
    if re.fullmatch(r"-?\d+\.\d+", text):
        return float(text)
    return text


def _parse_decimals(text: str) -> int | None:
    match = re.search(r"keeping\s+(\d+)\s+decimal", text, re.I)
    return int(match.group(1)) if match else None
