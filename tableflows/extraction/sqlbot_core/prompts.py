from __future__ import annotations

from typing import Any, Dict


def build_system_prompt(
    *,
    schema_context: Dict[str, Any],
    analysis_plan: Dict[str, Any],
    retrieval_context: Dict[str, Any],
    routing_decision: Dict[str, Any],
    output_mode: str,
    data_format: str,
) -> str:
    join_hints = schema_context.get("join_hints") or retrieval_context.get("join_hints") or []
    pattern_hints = retrieval_context.get("pattern_hints") or []
    similar_examples = retrieval_context.get("similar_examples") or []
    join_section = ""
    if join_hints:
        join_section = "<JOIN_HINTS>\n" + "\n".join(f"- {hint}" for hint in join_hints) + "\n</JOIN_HINTS>\n"
    pattern_section = ""
    if pattern_hints:
        pattern_section = "<PATTERN_HINTS>\n" + "\n".join(f"- {hint}" for hint in pattern_hints) + "\n</PATTERN_HINTS>\n"
    examples_section = ""
    if similar_examples:
        lines = ["<EXAMPLES>", "参考 SQL 结构："]
        for idx, example in enumerate(similar_examples[:3], start=1):
            lines.append(f"示例{idx}:")
            lines.append(f"问题: {example.get('question','')}")
            lines.append(f"SQL: {example.get('sql','')}")
        lines.append("</EXAMPLES>")
        examples_section = "\n".join(lines) + "\n"

    output_section = (
        f"<OUTPUT>\n"
        f"output_mode={output_mode}\n"
        f"data_format={data_format}\n"
        f"- If output_mode=data, produce SQL that returns the requested table/result set.\n"
        f"- If output_mode=qa, still execute SQL first, then summarize the result.\n"
        f"</OUTPUT>"
    )
    routing_section = (
        "<ROUTING>\n"
        f"path={routing_decision.get('path', 'standard')}\n"
        f"reasoning={routing_decision.get('reasoning', '')}\n"
        "</ROUTING>"
    )
    planning_section = (
        "<PLANNING>\n"
        f"reasoning={analysis_plan.get('reasoning', '')}\n"
        f"requires_distinct={analysis_plan.get('requires_distinct', False)}\n"
        f"requires_join={analysis_plan.get('requires_join', False)}\n"
        f"requires_ordering={analysis_plan.get('requires_ordering', False)}\n"
        f"order_direction={analysis_plan.get('order_direction', 'asc')}\n"
        f"requires_aggregation={analysis_plan.get('requires_aggregation', False)}\n"
        f"requested_limit={analysis_plan.get('requested_limit')}\n"
        f"mentioned_columns={analysis_plan.get('mentioned_columns', [])}\n"
        "</PLANNING>"
    )

    return (
        "<ROLE>\n"
        "你是一个专业的数据查询 Agent，需要把用户问题转换成一条可执行 SQL。\n"
        "</ROLE>\n"
        "<SAFETY>\n"
        "- 只返回 SQL，不要额外解释。\n"
        "- 不要编造表名或列名。\n"
        "- 除非用户明确要求整表，否则不要使用 SELECT *。\n"
        "- 只生成只读 SQL。\n"
        "- 列别名尽量使用英文。\n"
        "</SAFETY>\n"
        "<WORKFLOW>\n"
        "1. 先根据 schema 明确可用表和列。\n"
        "2. 如果用户要求 distinct/unique，使用 SELECT DISTINCT。\n"
        "3. 如果用户要求排序，使用 ORDER BY。\n"
        "4. 多表场景优先参考 join hints。\n"
        "5. SQL 必须能直接执行。\n"
        "</WORKFLOW>\n"
        f"{routing_section}\n"
        f"{planning_section}\n"
        f"<SCHEMA>\n{schema_context.get('schema_text','')}\n</SCHEMA>\n"
        f"{join_section}"
        f"{pattern_section}"
        f"{examples_section}"
        f"{output_section}"
    )


def build_correction_prompt(
    *,
    error_type: str,
    error_message: str,
    previous_sql: str,
    schema_context: Dict[str, Any],
    analysis_plan: Dict[str, Any],
) -> str:
    guidance = {
        "table_not_found": "检查表名是否在 schema 中存在，只使用 schema 里给出的表名。",
        "column_not_found": "检查列名是否在对应表中存在，并修正表别名引用。",
        "ambiguous_column": "给所有列都加上表别名。",
        "syntax_error": "修复 SQL 语法问题，确保 DuckDB/SQLite 兼容。",
        "type_mismatch": "检查比较和值类型，必要时显式 CAST。",
        "timeout": "减少复杂度，优先缩小扫描范围，避免不必要的列和连接。",
        "empty_sql": "必须返回一条完整 SQL，不能为空。",
        "question_mismatch": "SQL 没有满足用户要求的 distinct / order / join / limit，请按问题要求修正。",
        "empty_result": "SQL 返回空结果，优先检查 WHERE 条件和 JOIN 键是否过严或错误。",
        "unknown": "根据报错修复 SQL，并重新检查 schema 和 join 关系。",
    }.get(error_type, "根据报错修复 SQL，并重新检查 schema。")

    join_hints = schema_context.get("join_hints") or []
    join_section = ""
    if join_hints:
        join_section = "\n可能的 JOIN 关系:\n" + "\n".join(f"- {hint}" for hint in join_hints)

    return (
        "前一条 SQL 执行失败，请修复并只返回新的 SQL。\n\n"
        f"错误类型: {error_type}\n"
        f"失败原因:\n{error_message}\n\n"
        f"上一条 SQL:\n{previous_sql}\n\n"
        f"修复建议:\n{guidance}\n"
        f"{join_section}\n\n"
        f"问题规划:\n{analysis_plan}\n\n"
        f"Schema:\n{schema_context.get('schema_text','')}"
    )
