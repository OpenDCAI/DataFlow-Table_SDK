from __future__ import annotations

from typing import Any

from tableflows.agent_runtime.solution_plan import SolutionOperation, SolutionPlan


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, tuple):
        return list(value)
    return [value]


def _source_expr(ref: str, ref_to_var: dict[str, str]) -> str:
    if ref in ref_to_var:
        return ref_to_var[ref]
    if ref.startswith("_agent_temp"):
        raise ValueError(f"deterministic compiler cannot read temporary artifact directly: {ref}")
    return f"pd.read_csv(input_dir / {ref!r})"


def _compile_operation(op: SolutionOperation, idx: int, ref_to_var: dict[str, str]) -> list[str]:
    var = f"df_step_{idx}"
    lines: list[str] = []
    if op.op_type == "join":
        left_ref = str(op.parameters.get("left_path") or (op.input_refs[0] if op.input_refs else ""))
        right_ref = str(op.parameters.get("right_path") or (op.input_refs[1] if len(op.input_refs) > 1 else ""))
        lines.extend(
            [
                f"    # {op.source_step_id}: join",
                f"    left_{idx} = {_source_expr(left_ref, ref_to_var)}",
                f"    right_{idx} = {_source_expr(right_ref, ref_to_var)}",
                f"    {var} = left_{idx}.merge(right_{idx}, left_on={_as_list(op.parameters.get('left_key'))!r}, right_on={_as_list(op.parameters.get('right_key'))!r}, how={str(op.parameters.get('how') or 'inner')!r})",
            ]
        )
    elif op.op_type == "groupby":
        source = _source_expr(op.input_refs[0], ref_to_var)
        aggs = []
        named: dict[str, tuple[str, str]] = {}
        for agg in op.parameters.get("aggregations") or []:
            column = str(agg.get("column") or "")
            func = str(agg.get("function") or agg.get("agg") or "count")
            output_column = str(agg.get("output_column") or "")
            if output_column:
                named[output_column] = (column, func)
            elif column:
                aggs.append((column, func))
        if named:
            agg_expr = f".agg(**{named!r})"
        else:
            agg_expr = f".agg({{col: func for col, func in {aggs!r}}})"
        lines.extend(
            [
                f"    # {op.source_step_id}: groupby",
                f"    source_{idx} = {source}",
                f"    {var} = source_{idx}.groupby({list(op.parameters.get('keys') or [])!r}, dropna=False){agg_expr}.reset_index()",
            ]
        )
    elif op.op_type == "filter":
        source = _source_expr(op.input_refs[0], ref_to_var)
        condition = str(op.parameters.get("condition") or "")
        if not condition:
            raise ValueError(f"filter operation missing explicit condition: {op.source_step_id}")
        lines.extend(
            [
                f"    # {op.source_step_id}: filter",
                f"    source_{idx} = {source}",
                f"    {var} = source_{idx}.query({condition!r}, engine='python')",
            ]
        )
    elif op.op_type in {"filter_rows"}:
        source = _source_expr(op.input_refs[0], ref_to_var)
        condition = str(op.parameters.get("condition") or "")
        if not condition:
            raise ValueError(f"filter_rows operation missing explicit condition: {op.source_step_id}")
        lines.extend(
            [
                f"    # {op.source_step_id}: lifted filter",
                f"    source_{idx} = {source}",
                f"    {var} = source_{idx}.query({condition!r}, engine='python')",
            ]
        )
    elif op.op_type in {"sort", "sort_values"}:
        source = _source_expr(op.input_refs[0], ref_to_var)
        lines.extend(
            [
                f"    # {op.source_step_id}: sort",
                f"    source_{idx} = {source}",
                f"    {var} = source_{idx}.sort_values({list(op.parameters.get('keys') or [])!r}, ascending={_as_list(op.parameters.get('ascending', True))!r}, kind='mergesort')",
            ]
        )
    elif op.op_type == "projection":
        source = _source_expr(op.input_refs[0], ref_to_var)
        columns = [str(col) for col in (op.parameters.get("columns") or [])]
        if not columns:
            raise ValueError(f"projection operation missing columns: {op.source_step_id}")
        lines.extend(
            [
                f"    # {op.source_step_id}: lifted projection",
                f"    source_{idx} = {source}",
                f"    {var} = source_{idx}[{columns!r}].copy()",
            ]
        )
    elif op.op_type == "rename_columns":
        source = _source_expr(op.input_refs[0], ref_to_var)
        mapping = {str(k): str(v) for k, v in (op.parameters.get("mapping") or {}).items()}
        if not mapping:
            raise ValueError(f"rename_columns operation missing mapping: {op.source_step_id}")
        lines.extend(
            [
                f"    # {op.source_step_id}: lifted rename",
                f"    source_{idx} = {source}",
                f"    {var} = source_{idx}.rename(columns={mapping!r})",
            ]
        )
    elif op.op_type == "derive_column":
        source = _source_expr(op.input_refs[0], ref_to_var)
        column = str(op.parameters.get("column") or "")
        expression = str(op.parameters.get("expression") or "")
        if not column or "__" in column or not expression:
            raise ValueError(f"derive_column operation missing safe column/expression: {op.source_step_id}")
        lines.extend(
            [
                f"    # {op.source_step_id}: lifted derive column",
                f"    source_{idx} = {source}",
                f"    {var} = source_{idx}.copy()",
                f"    {var}[{column!r}] = {expression.replace('__df__', var)}",
            ]
        )
    elif op.op_type == "fillna":
        source = _source_expr(op.input_refs[0], ref_to_var)
        columns = [str(col) for col in (op.parameters.get("columns") or [])]
        value = op.parameters.get("value")
        lines.extend([f"    # {op.source_step_id}: lifted fillna", f"    source_{idx} = {source}", f"    {var} = source_{idx}.copy()"])
        if columns:
            for col in columns:
                lines.append(f"    {var}[{col!r}] = {var}[{col!r}].fillna({value!r})")
        else:
            lines.append(f"    {var} = {var}.fillna({value!r})")
    elif op.op_type == "groupwise_mode_fill":
        source = _source_expr(op.input_refs[0], ref_to_var)
        group_keys = [str(col) for col in (op.parameters.get("group_keys") or [])]
        target_column = str(op.parameters.get("target_column") or "")
        tie_policy = str(op.parameters.get("tie_policy") or "first")
        fallback_value = op.parameters.get("fallback_value")
        if not group_keys or not target_column:
            raise ValueError(f"groupwise_mode_fill missing group_keys/target_column: {op.source_step_id}")
        lines.extend(
            [
                f"    # {op.source_step_id}: typed groupwise mode fill",
                f"    source_{idx} = {source}",
                f"    {var} = source_{idx}.copy()",
                f"    group_keys_{idx} = {group_keys!r}",
                f"    target_column_{idx} = {target_column!r}",
                f"    tie_policy_{idx} = {tie_policy!r}",
                f"    fallback_value_{idx} = {fallback_value!r}",
                f"    mode_by_group_{idx} = {{}}",
                f"    for key_{idx}, group_{idx} in {var}.groupby(group_keys_{idx}, dropna=False, sort=False):",
                f"        key_tuple_{idx} = key_{idx} if isinstance(key_{idx}, tuple) else (key_{idx},)",
                f"        counts_{idx} = group_{idx}[target_column_{idx}].dropna().value_counts()",
                f"        if counts_{idx}.empty:",
                f"            mode_by_group_{idx}[key_tuple_{idx}] = fallback_value_{idx}",
                f"            continue",
                f"        max_count_{idx} = counts_{idx}.max()",
                f"        modes_{idx} = list(counts_{idx}[counts_{idx} == max_count_{idx}].index)",
                f"        if len(modes_{idx}) > 1 and tie_policy_{idx} == 'ambiguous':",
                f"            value_{idx} = fallback_value_{idx}",
                f"        elif tie_policy_{idx} == 'min':",
                f"            value_{idx} = min(modes_{idx})",
                f"        elif tie_policy_{idx} == 'max':",
                f"            value_{idx} = max(modes_{idx})",
                f"        else:",
                f"            value_{idx} = modes_{idx}[0]",
                f"        if value_{idx} is None:",
                f"            value_{idx} = fallback_value_{idx}",
                f"        mode_by_group_{idx}[key_tuple_{idx}] = value_{idx}",
                f"    def _fill_groupwise_mode_{idx}(row):",
                f"        if pd.notna(row[target_column_{idx}]):",
                f"            return row[target_column_{idx}]",
                f"        key_tuple = tuple(row[key] for key in group_keys_{idx})",
                f"        return mode_by_group_{idx}.get(key_tuple, fallback_value_{idx})",
                f"    {var}[target_column_{idx}] = {var}.apply(_fill_groupwise_mode_{idx}, axis=1)",
            ]
        )
    elif op.op_type == "groupby_aggregate":
        source = _source_expr(op.input_refs[0], ref_to_var)
        named: dict[str, tuple[str, str]] = {}
        for agg in op.parameters.get("aggregations") or []:
            output_column = str(agg.get("output_column") or "")
            column = str(agg.get("column") or "")
            func = str(agg.get("function") or "count")
            if output_column and column:
                named[output_column] = (column, func)
        if not named:
            raise ValueError(f"groupby_aggregate operation missing named aggregations: {op.source_step_id}")
        lines.extend(
            [
                f"    # {op.source_step_id}: lifted groupby aggregate",
                f"    source_{idx} = {source}",
                f"    {var} = source_{idx}.groupby({list(op.parameters.get('keys') or [])!r}, dropna=False).agg(**{named!r}).reset_index()",
            ]
        )
    elif op.op_type == "concat":
        sources = [_source_expr(ref, ref_to_var) for ref in op.input_refs]
        lines.extend(
            [
                f"    # {op.source_step_id}: lifted concat",
                f"    {var} = pd.concat([{', '.join(sources)}], axis={int(op.parameters.get('axis') or 0)}, ignore_index={bool(op.parameters.get('ignore_index'))!r})",
            ]
        )
    elif op.op_type == "passthrough":
        source = _source_expr(op.input_refs[0], ref_to_var)
        lines.extend([f"    # {op.source_step_id}: lifted passthrough", f"    {var} = {source}.copy()"])
    elif op.op_type == "write_csv":
        source = _source_expr(op.input_refs[0], ref_to_var)
        lines.extend([f"    # {op.source_step_id}: write", f"    {var} = {source}.copy()"])
    else:
        raise ValueError(f"unsupported deterministic operation: {op.op_type}")
    if op.output_ref:
        ref_to_var[op.output_ref] = var
    lines.append("")
    return lines


def compile_solution_plan_to_pandas(plan: SolutionPlan, output_path_dir: str = "output_dir") -> str:
    if plan.synthesis_mode != "deterministic":
        raise ValueError(f"plan is not deterministic: {plan.synthesis_mode}; reasons={plan.blocked_reasons}")
    lines = [
        "from __future__ import annotations",
        "",
        "import argparse",
        "from pathlib import Path",
        "",
        "import pandas as pd",
        "",
        "",
        "def main() -> None:",
        "    parser = argparse.ArgumentParser()",
        "    parser.add_argument('--input', default='.')",
        "    parser.add_argument('--output_path_dir', default='.')",
        "    args = parser.parse_args()",
        "    input_dir = Path(args.input)",
        "    output_dir = Path(args.output_path_dir)",
        "    output_dir.mkdir(parents=True, exist_ok=True)",
        "",
    ]
    ref_to_var: dict[str, str] = {}
    last_var = ""
    for idx, op in enumerate(plan.operations, start=1):
        if not op.supported:
            raise ValueError(f"unsupported operation in deterministic plan: {op.source_step_id}")
        op_lines = _compile_operation(op, idx, ref_to_var)
        lines.extend(op_lines)
        if op.output_ref:
            last_var = ref_to_var[op.output_ref]
    if not last_var:
        raise ValueError("plan has no final dataframe")
    lines.append(f"    df_final = {last_var}.copy()")
    if plan.final_projection:
        lines.extend(
            [
                f"    expected_columns = {plan.final_projection!r}",
                "    missing = [col for col in expected_columns if col not in df_final.columns]",
                "    assert not missing, f'missing required output columns: {missing}'",
                "    df_final = df_final[expected_columns]",
                "    assert list(df_final.columns) == expected_columns",
            ]
        )
    lines.extend(
        [
            f"    df_final.to_csv(output_dir / {plan.output_path!r}, index=False)",
            "",
            "",
            "if __name__ == '__main__':",
            "    main()",
            "",
        ]
    )
    return "\n".join(lines)


def build_scoped_model_assisted_prompt(op: SolutionOperation, *, input_columns: list[str], expected_output_columns: list[str]) -> str:
    return (
        "Synthesize only this one table operation as a pure function. Do not write a full solution script.\n"
        "Function signature:\n"
        "def op_custom_transform(df: pd.DataFrame) -> pd.DataFrame:\n"
        f"Operation step id: {op.source_step_id}\n"
        f"Input columns: {input_columns}\n"
        f"Expected output columns: {expected_output_columns}\n"
        f"Observation summary: {op.parameters.get('observation_summary', '')}\n"
        "Allowed libraries: pandas, numpy.\n"
        "Forbidden: file reads, file writes, network, subprocess, gold/evaluator/hidden access.\n"
        "Return only the function body in a fenced Python block."
    )
