"""Adaptive Claude Agent SDK runner for the analysis stage.

The runner uses deterministic routing, route-specific tool menus, SDK JSON
schema output, and structured lifecycle events suitable for an SSE UI.
"""

from __future__ import annotations

import json
import logging
import re
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient
from claude_agent_sdk.types import (
    AssistantMessage,
    HookMatcher,
    ResultMessage,
    StreamEvent,
    TextBlock,
    ToolUseBlock,
)

from tableflow.core.config import (
    claude_sdk_env,
    claude_setting_sources,
    find_claude_settings_path,
)

from ..config import RunConfig
from ..quality import QUALITY_PROMPT, QualityLedger, output_schema
from ..prompts.system_prompts import (
    ANALYSIS_OUTPUT_JSON_SCHEMA,
    build_orchestrator_system,
)
from ..routing import AnalysisRoute
from ..tools.insight_tools import build_insight_mcp_server
from ..tools.executor import DockerAnalysisExecutor
from ..tools.local_executor import LocalAnalysisExecutor
from .subagents import build_subagents

logger = logging.getLogger(__name__)

ProgressCallback = Callable[[Dict[str, Any]], None]

_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL | re.I)


def _empty_payload(route: AnalysisRoute) -> Dict[str, Any]:
    return {
        "status": "completed",
        "response_type": route.response_type,
        "answer": "",
        "summary": "",
        "question_answers": [],
        "follow_up_suggestions": [],
        "key_findings": [],
        "supporting_details": [],
        "recommendations": [],
        "limitations": [],
        "synthesized_insights": [],
        "raw_insights": [],
        "detailed_appendix": {
            "analysis_plan": [],
            "per_source": {},
            "image_findings": [],
            "cross_findings": [],
        },
    }


def _as_string_list(value: Any) -> List[str]:
    if not isinstance(value, list):
        return []
    return [str(item).strip() for item in value if str(item).strip()]


def _normalize_payload(payload: Dict[str, Any], route: AnalysisRoute) -> Dict[str, Any]:
    """Normalize structured output and gracefully upgrade the legacy schema."""

    out = _empty_payload(route)
    if not isinstance(payload, dict):
        return out

    answer = str(payload.get("answer") or "").strip()
    summary = str(payload.get("summary") or "").strip()
    legacy_insights = _as_string_list(payload.get("synthesized_insights"))
    if not answer:
        pieces = [summary, *legacy_insights]
        answer = "\n\n".join(piece for piece in pieces if piece)

    out["answer"] = answer
    if isinstance(payload.get("analysis_checks"), dict):
        out["analysis_checks"] = payload["analysis_checks"]
    out["summary"] = summary or (answer[:240] if answer else "")
    out["response_type"] = route.response_type
    question_answers: List[Dict[str, Any]] = []
    for item in payload.get("question_answers") or []:
        if not isinstance(item, dict):
            continue
        question = str(item.get("question") or "").strip()
        item_answer = str(item.get("answer") or "").strip()
        if not question or not item_answer:
            continue
        question_answers.append(
            {
                "question": question,
                "answer": item_answer,
                "evidence": _as_string_list(item.get("evidence")),
                "limitation": str(item.get("limitation") or "").strip(),
            }
        )
    out["question_answers"] = question_answers
    suggestions: List[Dict[str, str]] = []
    for item in payload.get("follow_up_suggestions") or []:
        if not isinstance(item, dict):
            continue
        label = str(item.get("label") or "").strip()
        next_question = str(item.get("question") or "").strip()
        if not label or not next_question:
            continue
        suggestions.append(
            {
                "label": label,
                "question": next_question,
                "rationale": str(item.get("rationale") or "").strip(),
            }
        )
    out["follow_up_suggestions"] = suggestions[:4]

    findings: List[Dict[str, Any]] = []
    for item in payload.get("key_findings") or []:
        if not isinstance(item, dict):
            continue
        finding = str(item.get("finding") or item.get("claim") or "").strip()
        if not finding:
            continue
        confidence = str(item.get("confidence") or "medium").lower()
        if confidence not in {"high", "medium", "low"}:
            confidence = "medium"
        findings.append(
            {
                "title": str(item.get("title") or "关键发现").strip(),
                "finding": finding,
                "evidence": _as_string_list(item.get("evidence")),
                "sources": _as_string_list(item.get("sources")),
                "confidence": confidence,
            }
        )
    if not findings and legacy_insights:
        findings = [
            {
                "title": f"发现 {idx}",
                "finding": text,
                "evidence": [],
                "sources": [],
                "confidence": "medium",
            }
            for idx, text in enumerate(legacy_insights, 1)
        ]
    out["key_findings"] = findings
    out["supporting_details"] = _as_string_list(payload.get("supporting_details"))
    out["recommendations"] = _as_string_list(payload.get("recommendations"))
    out["limitations"] = _as_string_list(payload.get("limitations"))
    out["raw_insights"] = _as_string_list(payload.get("raw_insights"))
    out["synthesized_insights"] = (
        legacy_insights or [item["finding"] for item in findings]
    )

    appendix = payload.get("detailed_appendix")
    if not isinstance(appendix, dict):
        appendix = {}
    per_source: Dict[str, Dict[str, Any]] = {}
    for name, item in (appendix.get("per_source") or {}).items():
        if not isinstance(item, dict):
            continue
        per_source[str(name)] = {
            "summary": str(item.get("summary") or ""),
            "findings": _as_string_list(item.get("findings") or item.get("insights")),
            "evidence": _as_string_list(item.get("evidence")),
        }
    out["detailed_appendix"] = {
        "analysis_plan": _as_string_list(appendix.get("analysis_plan")),
        "per_source": per_source,
        "image_findings": _as_string_list(appendix.get("image_findings")),
        "cross_findings": _as_string_list(appendix.get("cross_findings")),
    }
    return out


def _try_parse(text: str, route: AnalysisRoute) -> Optional[Dict[str, Any]]:
    if not text:
        return None
    candidates = [match.group(1) for match in _FENCE_RE.finditer(text)]
    candidates.append(text.strip())
    decoder = json.JSONDecoder()
    for candidate in candidates:
        try:
            value = json.loads(candidate)
        except Exception:
            value = None
            for idx, char in enumerate(candidate):
                if char != "{":
                    continue
                try:
                    value, _ = decoder.raw_decode(candidate[idx:])
                    break
                except Exception:
                    continue
        if isinstance(value, dict):
            return _normalize_payload(value, route)
    return None


@dataclass
class RunArtifacts:
    analysis_id: str = ""
    attempt_id: int = 1
    parent_attempt_id: Optional[int] = None
    response_language: str = "zh-CN"
    transcript: List[Dict[str, Any]] = field(default_factory=list)
    final_text: str = ""
    tool_calls: List[Dict[str, Any]] = field(default_factory=list)
    usage: Dict[str, Any] = field(default_factory=dict)
    cost_usd: float = 0.0
    duration_ms: int = 0
    duration_api_ms: int = 0
    num_turns: int = 0
    repaired: bool = False
    parse_error: Optional[str] = None
    result_status: Dict[str, Any] = field(default_factory=dict)
    route: Dict[str, Any] = field(default_factory=dict)
    runtime_config: Dict[str, Any] = field(default_factory=dict)
    quality_audit: Dict[str, Any] = field(default_factory=dict)
    events: List[Dict[str, Any]] = field(default_factory=list)
    phase_timings: Dict[str, int] = field(default_factory=dict)
    tool_metrics: List[Dict[str, Any]] = field(default_factory=list)
    tool_errors: List[Dict[str, Any]] = field(default_factory=list)
    evidence_ledger: List[Dict[str, Any]] = field(default_factory=list)
    evidence_soft_limit_reached: bool = False
    evidence_hard_limit_reached: bool = False
    attempts: List[Dict[str, Any]] = field(default_factory=list)
    ttft_ms: Optional[int] = None


class _ProgressEmitter:
    def __init__(
        self,
        artifacts: RunArtifacts,
        callback: Optional[ProgressCallback],
        *,
        analysis_id: str | None = None,
        attempt_id: int = 1,
        parent_attempt_id: int | None = None,
        response_language: str = "zh-CN",
    ) -> None:
        self.artifacts = artifacts
        self.quality_ledger = None
        self.callback = callback
        self.started = time.perf_counter()
        self.analysis_id = analysis_id or uuid.uuid4().hex[:12]
        self.artifacts.analysis_id = self.analysis_id
        self.attempt_id = attempt_id
        self.parent_attempt_id = parent_attempt_id
        self.response_language = response_language
        self.artifacts.attempt_id = attempt_id
        self.artifacts.parent_attempt_id = parent_attempt_id
        self.artifacts.response_language = response_language
        self.seq = 0
        self.tool_started: Dict[str, float] = {}
        self.tool_call_count = 0
        self.first_tool_at: Optional[float] = None
        self.synthesis_started_at: Optional[float] = None

    def emit(
        self,
        *,
        phase: str,
        status: str,
        title: str,
        detail: str = "",
        **extra: Any,
    ) -> None:
        self.seq += 1
        event = {
            "type": "analysis_event",
            "analysis_id": self.analysis_id,
            "attempt_id": self.attempt_id,
            "parent_attempt_id": self.parent_attempt_id,
            "response_language": self.response_language,
            "message_key": f"analysis.{phase}.{status}",
            "visibility": "user",
            "seq": self.seq,
            "phase": phase,
            "status": status,
            "title": title,
            "detail": detail,
            "elapsed_ms": int((time.perf_counter() - self.started) * 1000),
            **{key: value for key, value in extra.items() if value is not None},
        }
        self.artifacts.events.append(event)
        if self.callback is not None:
            try:
                self.callback(dict(event))
            except Exception as exc:  # pragma: no cover - UI callback is optional
                logger.debug("analysis progress callback failed: %s", exc)


class AnalysisRecoveryRequired(RuntimeError):
    """Signals that the attempt ended without evidence and needs orchestration."""

    def __init__(
        self,
        message: str,
        *,
        kind: str = "no_evidence",
        artifacts: RunArtifacts | None = None,
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.artifacts = artifacts


def _collect_text(message: AssistantMessage) -> str:
    return "\n".join(
        block.text for block in message.content if isinstance(block, TextBlock)
    )


def _safe_tool_input(value: Any) -> Dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    safe: Dict[str, Any] = {}
    for key, item in value.items():
        if key in {"path", "folder"}:
            safe[key] = str(item) if str(item).startswith("dataset://") else Path(str(item)).name
        elif isinstance(item, (str, int, float, bool)):
            text = str(item)
            safe[key] = text[:160] + ("…" if len(text) > 160 else "")
    return safe


def _provenance_tool_input(value: Any) -> Dict[str, Any]:
    """Keep reproducible primitive parameters while hiding absolute paths."""

    if not isinstance(value, dict):
        return {}
    safe: Dict[str, Any] = {}
    for key, item in value.items():
        if key in {"path", "folder"}:
            safe[key] = str(item) if str(item).startswith("dataset://") else Path(str(item)).name
        elif isinstance(item, str):
            safe[key] = item[:2_000] + ("…" if len(item) > 2_000 else "")
        elif isinstance(item, (int, float, bool)) or item is None:
            safe[key] = item
    return safe


def _tool_label(
    name: str, tool_input: Dict[str, Any], response_language: str = "zh-CN"
) -> str:
    short = name.rsplit("__", 1)[-1]
    labels_zh = {
        "describe_table": "读取表格结构",
        "list_columns": "识别字段",
        "list_sheets": "识别工作表",
        "pandas_query": "筛选并核对数据",
        "groupby_agg": "分组计算",
        "value_counts": "统计类别分布",
        "topk": "查找关键排名",
        "corr": "计算变量关系",
        "time_series": "计算时间序列",
        "list_sqlite_tables": "读取数据库目录",
        "read_sqlite_table": "查询数据库",
        "read_text_file": "读取背景资料",
        "describe_image": "理解图片内容",
        "extract_image_table": "提取图片表格",
        "image_metadata": "读取图片信息",
        "Agent": "并行分析数据源",
        "Task": "并行分析数据源",
    }
    labels_en = {
        "describe_table": "Inspect table structure",
        "list_columns": "Identify fields",
        "list_sheets": "List worksheets",
        "pandas_query": "Filter and verify data",
        "groupby_agg": "Calculate grouped metrics",
        "value_counts": "Calculate category distribution",
        "topk": "Find key rankings",
        "corr": "Calculate variable relationships",
        "time_series": "Calculate time series",
        "list_sqlite_tables": "Inspect database tables",
        "read_sqlite_table": "Query database",
        "read_text_file": "Read background material",
        "describe_image": "Inspect image content",
        "extract_image_table": "Extract image table",
        "image_metadata": "Read image metadata",
        "Agent": "Analyze sources in parallel",
        "Task": "Analyze sources in parallel",
    }
    labels = labels_zh if response_language == "zh-CN" else labels_en
    fallback = "执行关键计算" if response_language == "zh-CN" else "Run key calculation"
    label = labels.get(short) or labels.get(name) or fallback
    path = tool_input.get("path") or tool_input.get("folder")
    return f"{label} · {Path(str(path)).name}" if path else label


def _tool_phase(name: str) -> str:
    short = name.rsplit("__", 1)[-1]
    if short in {
        "describe_table",
        "list_columns",
        "list_sheets",
        "list_sqlite_tables",
        "read_sqlite_table",
        "read_text_file",
        "describe_image",
        "extract_image_table",
        "image_metadata",
    }:
        return "inspect"
    if short in {"Agent", "Task"}:
        return "delegate"
    return "compute"


def _tool_response_text(response: Any) -> str:
    if isinstance(response, str):
        return response
    if isinstance(response, list):
        return "\n".join(_tool_response_text(item) for item in response)
    if isinstance(response, dict):
        if response.get("type") == "text" and isinstance(response.get("text"), str):
            return response["text"]
        content = response.get("content")
        if isinstance(content, list):
            return _tool_response_text(content)
        try:
            return json.dumps(response, ensure_ascii=False, default=str)
        except Exception:
            return str(response)
    if isinstance(getattr(response, "text", None), str):
        return response.text
    return str(response or "")


def _tool_result_summary(
    name: str, response: Any, response_language: str = "zh-CN"
) -> str:
    text = _tool_response_text(response)
    try:
        data = json.loads(text)
    except Exception:
        data = None
    if isinstance(data, dict):
        if "rows" in data and "columns" in data:
            cols = data.get("columns") or []
            return (
                f"已读取 {data.get('rows')} 行、{len(cols)} 列"
                if response_language == "zh-CN"
                else f"Read {data.get('rows')} rows and {len(cols)} columns"
            )
        if "rows_matched" in data:
            return (
                f"已核对 {data.get('rows_matched')} 条匹配记录"
                if response_language == "zh-CN"
                else f"Verified {data.get('rows_matched')} matching rows"
            )
        if "groups" in data:
            return (
                f"已完成分组，得到 {data.get('groups')} 个结果组"
                if response_language == "zh-CN"
                else f"Calculated {data.get('groups')} result groups"
            )
        if isinstance(data.get("rows"), list):
            return (
                f"已得到 {len(data['rows'])} 条结果"
                if response_language == "zh-CN"
                else f"Calculated {len(data['rows'])} result rows"
            )
        if isinstance(data.get("tables"), list):
            return (
                f"已识别 {len(data['tables'])} 张数据表"
                if response_language == "zh-CN"
                else f"Identified {len(data['tables'])} tables"
            )
        if data.get("description"):
            return str(data["description"])[:180]
    compact = " ".join(text.split())
    return compact[:180] + ("…" if len(compact) > 180 else "")


def _table_loader_code(filename: str) -> list[str]:
    return [
        "from pathlib import Path",
        "import pandas as pd",
        "",
        f"path = Path({filename!r})  # 放到数据目录后可直接复现",
        "suffix = path.suffix.lower()",
        "if suffix == '.csv':",
        "    df = pd.read_csv(path)",
        "elif suffix in {'.xlsx', '.xls'}:",
        "    df = pd.read_excel(path)",
        "elif suffix in {'.json', '.jsonl'}:",
        "    df = pd.read_json(path, lines=suffix == '.jsonl')",
        "elif suffix == '.parquet':",
        "    df = pd.read_parquet(path)",
        "else:",
        "    raise ValueError(f'Unsupported table: {suffix}')",
        "",
    ]


def _reproducible_code(name: str, tool_input: Dict[str, Any]) -> str:
    """Render a compact, inspectable equivalent of a deterministic tool call."""
    if str(tool_input.get("path") or "").startswith("dataset://") or any(
        tool_input.get(key) not in (None, "", 0) for key in ("sheet", "encoding", "separator", "header_row", "where")
    ):
        # Stateful reads retain source/options/lineage in the result. Do not
        # label a generic pd.read_csv snippet as a replay of that snapshot.
        return ""

    short = name.rsplit("__", 1)[-1]
    filename = Path(str(tool_input.get("path") or "data.csv")).name
    lines = _table_loader_code(filename)
    if short == "describe_table":
        lines.extend(["print(df.dtypes)", "print(df.head())", "print({'rows': len(df), 'columns': len(df.columns)})"])
    elif short == "list_columns":
        lines.append("print(pd.DataFrame({'column': df.columns, 'dtype': df.dtypes.astype(str)}))")
    elif short == "pandas_query":
        expr = str(tool_input.get("expr") or "").strip()
        columns = [value.strip() for value in str(tool_input.get("columns") or "").split(",") if value.strip()]
        limit = int(tool_input.get("limit") or 50_000)
        lines.append(f"result = df.query({expr!r})" if expr else "result = df")
        if columns:
            lines.append(f"result = result[{columns!r}]")
        lines.extend([f"result = result.head({limit})", "print(result.to_string(index=False))"])
    elif short == "groupby_agg":
        keys = [value.strip() for value in str(tool_input.get("by") or "").split(",") if value.strip()]
        value = str(tool_input.get("value") or "")
        agg = str(tool_input.get("agg") or "sum")
        limit = int(tool_input.get("limit") or 200)
        lines.extend(
            [
                f"result = df.groupby({keys!r}, dropna=False)[{value!r}].agg({agg!r}).reset_index()",
                f"print(result.head({limit}).to_string(index=False))",
            ]
        )
    elif short == "value_counts":
        column = str(tool_input.get("column") or "")
        limit = int(tool_input.get("limit") or 50)
        lines.extend([f"result = df[{column!r}].value_counts(dropna=False).head({limit})", "print(result)"])
    elif short == "topk":
        column = str(tool_input.get("column") or "")
        k = int(tool_input.get("k") or 10)
        ascending = str(tool_input.get("ascending") or "false").lower() == "true"
        lines.extend([f"result = df.sort_values({column!r}, ascending={ascending!r}).head({k})", "print(result.to_string(index=False))"])
    elif short == "corr":
        columns = [value.strip() for value in str(tool_input.get("columns") or "").split(",") if value.strip()]
        selection = f"df[{columns!r}]" if columns else "df"
        lines.extend([f"result = {selection}.select_dtypes(include='number').corr()", "print(result)"])
    elif short == "time_series":
        time_column = str(tool_input.get("time_column") or "")
        value = str(tool_input.get("value") or "")
        freq = str(tool_input.get("freq") or "M")
        agg = str(tool_input.get("agg") or "sum")
        lines.extend(
            [
                f"df[{time_column!r}] = pd.to_datetime(df[{time_column!r}], errors='coerce')",
                f"result = df.dropna(subset=[{time_column!r}]).set_index({time_column!r})[{value!r}].resample({freq!r}).agg({agg!r})",
                "print(result.dropna())",
            ]
        )
    elif short in {"list_sqlite_tables", "read_sqlite_table"}:
        table = str(tool_input.get("table") or "")
        lines = [
            "from pathlib import Path",
            "import sqlite3",
            "import pandas as pd",
            "",
            f"path = Path({filename!r})",
            "with sqlite3.connect(path) as conn:",
        ]
        if short == "list_sqlite_tables":
            lines.append("    result = pd.read_sql_query(\"SELECT name FROM sqlite_master WHERE type='table'\", conn)")
        else:
            lines.append(f"    result = pd.read_sql_query('SELECT * FROM " + table.replace("'", "''") + "', conn)")
        lines.append("print(result.to_string(index=False))")
    elif short == "read_text_file":
        lines = ["from pathlib import Path", f"text = Path({filename!r}).read_text(encoding='utf-8')", "print(text)"]
    elif short in {"describe_image", "extract_image_table", "image_metadata"}:
        lines = [
            "from pathlib import Path",
            f"image_path = Path({filename!r})",
            f"# 复现动作：{short}。图片理解结果由只读视觉工具生成。",
            "print(image_path)",
        ]
    else:
        lines = [
            f"# Tool: {name}",
            f"# Inputs: {json.dumps(tool_input, ensure_ascii=False, default=str)}",
            "# 该步骤由分析子任务执行；运行结果保存在同一证据记录中。",
        ]
    return "\n".join(lines).rstrip() + "\n"


def _trace_explanation(
    name: str, tool_input: Dict[str, Any], response_language: str = "zh-CN"
) -> str:
    short = name.rsplit("__", 1)[-1]
    source = Path(str(tool_input.get("path") or tool_input.get("folder") or "当前数据")).name
    zh = response_language == "zh-CN"
    if short == "describe_table":
        return (
            f"读取 `{source}` 的行数、字段类型和少量样例，用来确认后续计算应使用哪些字段。"
            if zh
            else f"Inspect rows, field types, and a small sample from `{source}` to determine which fields can support later calculations."
        )
    if short == "list_columns":
        return (
            f"核对 `{source}` 的字段名和数据类型，避免把含义不同或不可计算的字段混在一起。"
            if zh
            else f"Check field names and data types in `{source}` so incompatible or semantically different fields are not mixed."
        )
    if short == "pandas_query":
        expr = str(tool_input.get("expr") or "全部记录")
        return (
            f"按照条件 `{expr}` 筛选 `{source}`，只保留与当前问题有关的记录和字段。"
            if zh
            else f"Filter `{source}` with `{expr}` and keep only records and fields relevant to the question."
        )
    if short == "groupby_agg":
        by = str(tool_input.get("by") or "指定维度")
        value = str(tool_input.get("value") or "目标指标")
        agg = str(tool_input.get("agg") or "sum")
        return (
            f"按 `{by}` 分组，对 `{value}` 执行 `{agg}` 聚合，用来比较不同组的指标差异。"
            if zh
            else f"Group by `{by}` and apply `{agg}` to `{value}` to compare metric differences across groups."
        )
    if short == "value_counts":
        column = str(tool_input.get("column") or "目标字段")
        return (
            f"统计 `{column}` 每个取值出现的次数，用来判断类别分布和集中程度。"
            if zh
            else f"Count each value in `{column}` to assess category distribution and concentration."
        )
    if short == "topk":
        column = str(tool_input.get("column") or "目标指标")
        k = tool_input.get("k") or 10
        return (
            f"按照 `{column}` 排序并保留前 {k} 条，用来识别排名最高或最低的对象。"
            if zh
            else f"Sort by `{column}` and retain the top {k} rows to identify the highest- or lowest-ranked records."
        )
    if short == "corr":
        columns = str(tool_input.get("columns") or "所有数值字段")
        return (
            f"计算 `{columns}` 之间的 Pearson 相关系数，只判断线性关联强弱，不把相关性解释为因果关系。"
            if zh
            else f"Calculate Pearson correlations among `{columns}` to measure linear association only, without treating correlation as causation."
        )
    if short == "time_series":
        time_column = str(tool_input.get("time_column") or "时间字段")
        value = str(tool_input.get("value") or "目标指标")
        freq = str(tool_input.get("freq") or "M")
        return (
            f"按 `{time_column}` 将 `{value}` 聚合到 `{freq}` 时间窗口，用来观察变化趋势、峰值和拐点。"
            if zh
            else f"Aggregate `{value}` over `{freq}` windows using `{time_column}` to inspect trends, peaks, and turning points."
        )
    if short in {"list_sqlite_tables", "read_sqlite_table"}:
        return (
            f"只读查询 `{source}` 中的数据表，确认表结构并提取当前问题需要的记录。"
            if zh
            else f"Query `{source}` read-only to inspect its tables and retrieve records needed for the question."
        )
    if short == "read_text_file":
        return (
            f"读取 `{source}` 中与分析相关的背景说明，用来限定指标含义和结论边界。"
            if zh
            else f"Read relevant background from `{source}` to constrain metric meaning and interpretation."
        )
    if short in {"describe_image", "extract_image_table", "image_metadata"}:
        return (
            f"读取 `{source}` 的视觉内容或表格信息，把图片中的可观察证据纳入分析。"
            if zh
            else f"Inspect visual or tabular content in `{source}` and incorporate observable image evidence."
        )
    return (
        "执行一个独立的只读分析子任务，并把得到的计算结果交给主分析器综合。"
        if zh
        else "Run an independent read-only analysis task and return its result to the main synthesizer."
    )


def _provenance_result(response: Any) -> Any:
    text = _tool_response_text(response)
    try:
        value = json.loads(text)
    except Exception:
        return text if len(text) <= 8_000 else text[:8_000] + "\n…（结果已截断）"
    if len(text) <= 8_000:
        return value
    if isinstance(value, dict):
        compact = {**value, "evidence_truncated": True}
        for limit in (3, 0):
            for key in ("rows", "head", "matrix", "columns", "sheets"):
                if isinstance(value.get(key), list):
                    compact[key] = value[key][:limit]
                    compact[key + "_omitted"] = max(0, len(value[key]) - limit)
            if len(json.dumps(compact, ensure_ascii=False, default=str)) <= 8_000:
                return compact
    return {"evidence_truncated": True, "preview": text[:4_000]}


def _build_hooks(emitter: _ProgressEmitter, route: AnalysisRoute) -> Dict[str, List[HookMatcher]]:
    async def pre_tool(data: Dict[str, Any], _tool_id: Any, _context: Any) -> Dict[str, Any]:
        name = str(data.get("tool_name") or "unknown")
        tool_use_id = str(data.get("tool_use_id") or "")
        tool_input = _safe_tool_input(data.get("tool_input"))
        if name.rsplit("__", 1)[-1] == "StructuredOutput":
            # Final answer delivery is never charged against evidence work.
            return {}
        if emitter.tool_call_count >= route.evidence_hard_limit:
            if not emitter.artifacts.evidence_hard_limit_reached:
                emitter.artifacts.evidence_hard_limit_reached = True
                emitter.emit(
                    phase="synthesize",
                    status="running",
                    title=(
                        "关键证据已准备，正在整理结论"
                        if route.response_language == "zh-CN"
                        else "Key evidence is ready; preparing the answer"
                    ),
                    detail=(
                        "后续将基于已核对的数据回答，并标明证据不足的部分"
                        if route.response_language == "zh-CN"
                        else "The answer will use verified evidence and flag any remaining gaps"
                    ),
                    reason_code="evidence_hard_limit_reached",
                    recovered=True,
                )
            return {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": (
                        "Evidence collection is complete. Do not call more data tools. "
                        "Return the final structured answer from the existing evidence; "
                        "StructuredOutput remains allowed."
                    ),
                }
            }
        if (
            emitter.tool_call_count >= route.evidence_soft_limit
            and not emitter.artifacts.evidence_soft_limit_reached
        ):
            emitter.artifacts.evidence_soft_limit_reached = True
            emitter.emit(
                phase="synthesize",
                status="running",
                title=(
                    "关键指标已核对，正在收敛答案"
                    if route.response_language == "zh-CN"
                    else "Key metrics are verified; converging on the answer"
                ),
                detail=(
                    "仅补齐仍缺失的关键证据"
                    if route.response_language == "zh-CN"
                    else "Only material evidence gaps will be filled"
                ),
                reason_code="evidence_soft_limit_reached",
            )
        emitter.tool_call_count += 1
        if emitter.first_tool_at is None:
            emitter.first_tool_at = time.perf_counter()
        if tool_use_id:
            emitter.tool_started[tool_use_id] = time.perf_counter()
        emitter.emit(
            phase=_tool_phase(name),
            status="started",
            title=_tool_label(name, tool_input, route.response_language),
            tool_name=name,
            tool_use_id=tool_use_id,
            tool_input=tool_input,
            agent_id=data.get("agent_id"),
            agent_type=data.get("agent_type"),
        )
        return {}

    async def post_tool(data: Dict[str, Any], _tool_id: Any, _context: Any) -> Dict[str, Any]:
        name = str(data.get("tool_name") or "unknown")
        tool_use_id = str(data.get("tool_use_id") or "")
        started = emitter.tool_started.pop(tool_use_id, None)
        duration_ms = int((time.perf_counter() - started) * 1000) if started else None
        if name.rsplit("__", 1)[-1] == "StructuredOutput":
            return {}
        summary = _tool_result_summary(
            name, data.get("tool_response"), route.response_language
        )
        metric = {
            "name": name,
            "phase": _tool_phase(name),
            "tool_use_id": tool_use_id,
            "duration_ms": duration_ms or 0,
            "started_elapsed_ms": (
                int((started - emitter.started) * 1000) if started else None
            ),
            "ended_elapsed_ms": int(
                (time.perf_counter() - emitter.started) * 1000
            ),
            "agent_id": data.get("agent_id"),
        }
        emitter.artifacts.tool_metrics.append(metric)
        response = data.get("tool_response")
        response_text = _tool_response_text(response)
        failed = (isinstance(response, dict) and bool(response.get("isError") or response.get("is_error"))) or any(
            line.lstrip().startswith("ERROR:") for line in response_text.splitlines()
        )
        metric["success"] = not failed
        if failed:
            emitter.artifacts.tool_errors.append({
                "name": name, "tool_use_id": tool_use_id,
                "error": response_text[:500], "duration_ms": duration_ms or 0,
            })
            emitter.emit(
                phase=_tool_phase(name), status="failed",
                title=_tool_label(name, _safe_tool_input(data.get("tool_input")), route.response_language),
                detail=response_text[:240], tool_name=name, tool_use_id=tool_use_id,
                duration_ms=duration_ms, agent_id=data.get("agent_id"),
            )
            return {}
        safe_input = _provenance_tool_input(data.get("tool_input"))
        evidence_id = (
            f"ev-a{emitter.attempt_id}-{len(emitter.artifacts.evidence_ledger) + 1:03d}"
        )
        emitter.artifacts.evidence_ledger.append(
            {
                "evidence_id": evidence_id,
                "attempt_id": emitter.attempt_id,
                "title": _tool_label(name, safe_input, route.response_language),
                "tool": name,
                "tool_input": safe_input,
                "summary": summary,
                "explanation": _trace_explanation(
                    name, safe_input, route.response_language
                ),
                "source": safe_input.get("path") or safe_input.get("folder"),
                "duration_ms": duration_ms or 0,
                "code": _reproducible_code(name, safe_input),
                "result": _provenance_result(data.get("tool_response")),
            }
        )
        emitter.emit(
            phase=_tool_phase(name),
            status="completed",
            title=_tool_label(
                name,
                _safe_tool_input(data.get("tool_input")),
                route.response_language,
            ),
            detail=summary,
            tool_name=name,
            tool_use_id=tool_use_id,
            duration_ms=duration_ms,
            result_preview=summary,
            agent_id=data.get("agent_id"),
            agent_type=data.get("agent_type"),
        )
        return {}

    async def tool_failure(data: Dict[str, Any], _tool_id: Any, _context: Any) -> Dict[str, Any]:
        name = str(data.get("tool_name") or "unknown")
        tool_use_id = str(data.get("tool_use_id") or "")
        if tool_use_id and any(item.get("tool_use_id") == tool_use_id for item in emitter.artifacts.tool_errors):
            return {}
        started = emitter.tool_started.pop(tool_use_id, None)
        duration_ms = int((time.perf_counter() - started) * 1000) if started else 0
        error = str(data.get("error") or "Tool execution failed")
        emitter.artifacts.tool_errors.append({
            "name": name, "tool_use_id": tool_use_id,
            "error": error[:500], "duration_ms": duration_ms,
        })
        emitter.artifacts.tool_metrics.append({
            "name": name, "phase": _tool_phase(name), "tool_use_id": tool_use_id,
            "duration_ms": duration_ms, "success": False,
            "ended_elapsed_ms": int((time.perf_counter() - emitter.started) * 1000),
        })
        emitter.emit(
            phase=_tool_phase(name),
            status="failed",
            title=_tool_label(
                name,
                _safe_tool_input(data.get("tool_input")),
                route.response_language,
            ),
            detail=str(
                data.get("error")
                or ("关键计算暂未完成" if route.response_language == "zh-CN" else "A key calculation did not complete")
            )[:240],
            tool_name=name,
            tool_use_id=data.get("tool_use_id"),
            agent_id=data.get("agent_id"),
        )
        return {}

    async def subagent_start(data: Dict[str, Any], _tool_id: Any, _context: Any) -> Dict[str, Any]:
        emitter.emit(
            phase="delegate",
            status="started",
            title=("子分析任务已启动" if route.response_language == "zh-CN" else "Source analysis started"),
            detail=str(data.get("agent_type") or "source_analyst"),
            agent_id=data.get("agent_id"),
            agent_type=data.get("agent_type"),
        )
        return {}

    async def subagent_stop(data: Dict[str, Any], _tool_id: Any, _context: Any) -> Dict[str, Any]:
        emitter.emit(
            phase="delegate",
            status="completed",
            title=("子分析任务已完成" if route.response_language == "zh-CN" else "Source analysis completed"),
            detail=str(data.get("agent_type") or "source_analyst"),
            agent_id=data.get("agent_id"),
            agent_type=data.get("agent_type"),
        )
        return {}

    hooks: Dict[str, List[HookMatcher]] = {
        "PreToolUse": [HookMatcher(hooks=[pre_tool])],
        "PostToolUse": [HookMatcher(hooks=[post_tool])],
        "PostToolUseFailure": [HookMatcher(hooks=[tool_failure])],
    }
    if route.execution_mode == "expanded":
        hooks["SubagentStart"] = [HookMatcher(hooks=[subagent_start])]
        hooks["SubagentStop"] = [HookMatcher(hooks=[subagent_stop])]
    return hooks


async def _drain(
    client: ClaudeSDKClient,
    artifacts: RunArtifacts,
    emitter: _ProgressEmitter,
) -> Tuple[str, Optional[ResultMessage]]:
    last_text = ""
    result: Optional[ResultMessage] = None
    synthesis_announced = False
    async for message in client.receive_response():
        if artifacts.ttft_ms is None:
            artifacts.ttft_ms = int((time.perf_counter() - emitter.started) * 1000)
        if isinstance(message, StreamEvent):
            event = message.event or {}
            if event.get("type") == "content_block_delta":
                delta = event.get("delta") or {}
                if delta.get("type") == "text_delta" and not synthesis_announced:
                    synthesis_announced = True
                    emitter.synthesis_started_at = time.perf_counter()
                    emitter.emit(
                        phase="synthesize",
                        status="started",
                        title=(
                            "正在组织面向问题的回答"
                            if emitter.response_language == "zh-CN"
                            else "Preparing the answer to your question"
                        ),
                    )
        elif isinstance(message, AssistantMessage):
            text = _collect_text(message)
            if text:
                has_tool_use = any(
                    isinstance(block, ToolUseBlock) for block in message.content
                )
                if not synthesis_announced and not has_tool_use:
                    synthesis_announced = True
                    emitter.synthesis_started_at = time.perf_counter()
                    emitter.emit(
                        phase="synthesize",
                        status="started",
                        title=(
                            "正在组织面向问题的回答"
                            if emitter.response_language == "zh-CN"
                            else "Preparing the answer to your question"
                        ),
                    )
                last_text = text
                artifacts.transcript.append({"role": "assistant", "text": text})
            for block in message.content:
                if isinstance(block, ToolUseBlock):
                    artifacts.tool_calls.append(
                        {
                            "name": block.name,
                            "id": block.id,
                            "input": _safe_tool_input(getattr(block, "input", {})),
                        }
                    )
        elif isinstance(message, ResultMessage):
            result = message
    return last_text, result


def _merge_result(artifacts: RunArtifacts, result: Optional[ResultMessage]) -> None:
    if result is None:
        return
    artifacts.result_status = {
        "subtype": str(getattr(result, "subtype", "") or ""),
        "is_error": bool(getattr(result, "is_error", False)),
        "api_error_status": getattr(result, "api_error_status", None),
    }
    artifacts.duration_ms += int(getattr(result, "duration_ms", 0) or 0)
    artifacts.duration_api_ms += int(getattr(result, "duration_api_ms", 0) or 0)
    artifacts.num_turns += int(getattr(result, "num_turns", 0) or 0)
    artifacts.cost_usd += float(getattr(result, "total_cost_usd", 0.0) or 0.0)
    usage = getattr(result, "usage", None) or {}
    for key, value in usage.items():
        if isinstance(value, (int, float)):
            artifacts.usage[key] = artifacts.usage.get(key, 0) + value


def _result_error(result: Optional[ResultMessage]) -> str:
    if result is None or not bool(getattr(result, "is_error", False)):
        return ""
    if (
        str(getattr(result, "subtype", "") or "") == "success"
        and isinstance(getattr(result, "structured_output", None), dict)
    ):
        # Some CLI/gateway combinations have emitted is_error=true alongside a
        # successful structured result. The schema-validated payload is the
        # stronger signal in that contradictory case.
        return ""
    details: List[str] = []
    result_text = str(getattr(result, "result", "") or "").strip()
    if result_text:
        details.append(result_text)
    details.extend(
        str(item) for item in (getattr(result, "errors", None) or []) if item
    )
    api_status = getattr(result, "api_error_status", None)
    if api_status:
        details.append(f"api_error_status={api_status}")
    subtype = str(getattr(result, "subtype", "") or "").strip()
    if subtype and subtype != "success":
        details.append(f"subtype={subtype}")
    return "; ".join(details) or "分析模型返回了错误结果"


def _is_max_turns_error(error: str) -> bool:
    lowered = (error or "").lower()
    return "max_turn" in lowered or "maximum number of turns" in lowered


def _language_mismatch(payload: Dict[str, Any], response_language: str) -> bool:
    text = " ".join(
        [
            str(payload.get("answer") or ""),
            str(payload.get("summary") or ""),
            *[
                str(item.get("finding") or "")
                for item in (payload.get("key_findings") or [])
                if isinstance(item, dict)
            ],
        ]
    )
    # Ignore inline code and file/column tokens when judging the prose language.
    text = re.sub(r"`[^`]+`", "", text)
    cjk = len(re.findall(r"[\u3400-\u9fff]", text))
    latin = len(re.findall(r"\b[A-Za-z]{2,}\b", text))
    if response_language == "zh-CN":
        return latin >= 20 and cjk < max(8, latin // 2)
    return cjk >= 12 and latin < max(8, cjk // 2)


def _build_options(
    cfg: RunConfig,
    route: AnalysisRoute,
    emitter: _ProgressEmitter,
    workspace_root: str | Path | None = None,
) -> ClaudeAgentOptions:
    configured = set(cfg.allowed_tools or [])
    allowed_tools = [
        name for name in route.allowed_tools if not configured or name in configured
    ]
    executor = None
    execution_tool = "mcp__insight__execute_analysis"
    backend = cfg.effective_execution_backend
    if backend != "disabled" and "tabular" in route.categories and (not configured or execution_tool in configured):
        if workspace_root is None:
            raise ValueError("sandbox execution requires an analysis workspace")
        artifact_root = cfg.savedir_for_flag(Path(workspace_root).name) / "executions" / emitter.analysis_id / f"attempt-{emitter.attempt_id}"
        if backend == "local":
            executor = LocalAnalysisExecutor(artifact_root, timeout=cfg.sandbox_timeout_s, max_calls=cfg.execution_max_calls)
        else:
            if not cfg.sandbox_image:
                raise ValueError("docker execution requires sandbox_image")
            executor = DockerAnalysisExecutor(cfg.sandbox_image, artifact_root,
                                              timeout=cfg.sandbox_timeout_s, max_calls=cfg.execution_max_calls)
        executor.preflight()
        allowed_tools.append(execution_tool)
    emitter.artifacts.runtime_config = {
        "quality_mode": cfg.quality_mode,
        "execution_budget": cfg.execution_budget,
        "effective_allowed_tools": list(allowed_tools),
        "sandbox": {
            "enabled": executor is not None,
            "backend": backend if executor is not None else "disabled",
            "security_isolation": executor is not None and backend == "docker",
            "image": cfg.sandbox_image if executor is not None and backend == "docker" else None,
            "timeout_s": cfg.sandbox_timeout_s if executor is not None else None,
            "max_calls": cfg.execution_max_calls if executor is not None else None,
        },
    }
    if cfg.quality_mode == "checked":
        emitter.quality_ledger = QualityLedger()
    server = build_insight_mcp_server(allowed_tools, workspace_root=workspace_root, executor=executor,
                                      quality_ledger=emitter.quality_ledger)
    agent_cfg = RunConfig(**cfg.__dict__)
    if executor is None:
        agent_cfg.sandbox_image = None
        agent_cfg.execution_backend = "disabled"
    agent_cfg.subagent_max_turns = min(
        cfg.subagent_max_turns,
        route.subagent_max_turns or cfg.subagent_max_turns,
    )
    agents = (
        build_subagents(agent_cfg, route)
        if route.execution_mode == "expanded"
        else None
    )
    env = claude_sdk_env(cfg.extra_env)
    system_prompt = build_orchestrator_system(route)
    if cfg.quality_mode == "checked":
        system_prompt += QUALITY_PROMPT
    if executor is not None:
        system_prompt += (
            "\nA configured Python runtime is available through execute_analysis. "
            "Open/select data with the table tools, then pass their dataset_id handles. "
            "Compute derived columns, statistical tests and models in Python instead of "
            "inferring results from previews. Assign compact JSON-compatible metrics to result. "
            "Use the requested null policy, ddof, seed and methods. Execution success alone "
            "does not verify correctness. Use traceback feedback for bounded corrections."
            " Missing/nonfinite metrics become null with normalization warnings, never zero. "
            "Mappings with non-string keys are returned as typed key/value entries. "
            "Do not describe null values as measured results."
        )
    option_kwargs: Dict[str, Any] = dict(
        system_prompt=system_prompt,
        model=cfg.model_name,
        fallback_model=None,
        tools=["Agent"] if route.execution_mode == "expanded" else [],
        mcp_servers={"insight": server},
        strict_mcp_config=True,
        allowed_tools=allowed_tools,
        disallowed_tools=list(cfg.disallowed_tools),
        agents=agents,
        permission_mode=cfg.permission_mode,
        max_turns=min(cfg.max_turns, route.max_turns),
        env=env,
        setting_sources=claude_setting_sources("ANALYSIS"),
        include_partial_messages=True,
        hooks=_build_hooks(emitter, route),
        output_format={"type": "json_schema", "schema": output_schema(ANALYSIS_OUTPUT_JSON_SCHEMA, cfg.quality_mode == "checked")},
        effort=route.effort,
    )
    settings_path = find_claude_settings_path("ANALYSIS")
    if settings_path:
        option_kwargs["settings"] = settings_path
    return ClaudeAgentOptions(**option_kwargs)


def _build_user_prompt(
    folder: str,
    question: str,
    meta: Dict[str, Any],
    inputs: List[Dict[str, Any]],
    route: AnalysisRoute,
) -> str:
    manifest = [
        {
            "name": item.get("name"),
            "path": item.get("path"),
            "category": item.get("category"),
            "size_bytes": item.get("size_bytes"),
        }
        for item in inputs
    ]
    extra_meta = {
        key: value
        for key, value in (meta or {}).items()
        if key not in {"goal", "question"}
    }
    if route.response_language == "zh-CN":
        return (
            f"用户问题：\n{question or '请根据这些数据给出有用但简洁的分析。'}\n\n"
            f"执行模式：{route.execution_mode}；交付方式：{route.delivery_mode}\n"
            f"规划原因：{route.reason}\n"
            f"数据目录：{folder}\n"
            "可用输入如下。请直接使用这些准确路径；清单已经确定，不要再调用工具枚举目录：\n"
            + json.dumps(manifest, ensure_ascii=False, indent=2)
            + ("\n\n补充背景：\n" + json.dumps(extra_meta, ensure_ascii=False, default=str)
               if extra_meta else "")
        )
    return (
        f"User question:\n{question or 'Provide a useful but concise analysis of these data.'}\n\n"
        f"Execution mode: {route.execution_mode}; delivery mode: {route.delivery_mode}\n"
        f"Planning reason: {route.reason}\n"
        f"Data folder: {folder}\n"
        "Available inputs (use these exact paths; the manifest is already known, "
        "so do not spend a tool call listing the folder):\n"
        + json.dumps(manifest, ensure_ascii=False, indent=2)
        + ("\n\nAdditional context:\n" + json.dumps(extra_meta, ensure_ascii=False, default=str)
           if extra_meta else "")
    )


def _build_no_tool_options(
    cfg: RunConfig, route: AnalysisRoute, *, max_turns: int
) -> ClaudeAgentOptions:
    option_kwargs: Dict[str, Any] = dict(
        system_prompt=(
            build_orchestrator_system(route)
            + (QUALITY_PROMPT if cfg.quality_mode == "checked" else "")
            + "\nThis is a synthesis-only recovery. Do not request or call any tool. "
            "Use only the supplied evidence and return the required structured answer."
        ),
        model=cfg.model_name,
        fallback_model=None,
        tools=[],
        allowed_tools=[],
        disallowed_tools=list(cfg.disallowed_tools),
        permission_mode=cfg.permission_mode,
        max_turns=max(2, max_turns),
        env=claude_sdk_env(cfg.extra_env),
        setting_sources=claude_setting_sources("ANALYSIS"),
        include_partial_messages=True,
        output_format={"type": "json_schema", "schema": output_schema(ANALYSIS_OUTPUT_JSON_SCHEMA, cfg.quality_mode == "checked")},
        effort="low",
    )
    settings_path = find_claude_settings_path("ANALYSIS")
    if settings_path:
        option_kwargs["settings"] = settings_path
    return ClaudeAgentOptions(**option_kwargs)


async def _run_no_tool_structured(
    *,
    prompt: str,
    cfg: RunConfig,
    route: AnalysisRoute,
    artifacts: RunArtifacts,
    emitter: _ProgressEmitter,
) -> Optional[Dict[str, Any]]:
    options = _build_no_tool_options(
        cfg, route, max_turns=route.reserved_synthesis_turns
    )
    async with ClaudeSDKClient(options=options) as client:
        await client.query(prompt)
        last_text, result = await _drain(client, artifacts, emitter)
        if last_text:
            artifacts.final_text = last_text
        _merge_result(artifacts, result)
        if _result_error(result):
            return None
        structured = getattr(result, "structured_output", None) if result else None
        if isinstance(structured, dict):
            return _normalize_payload(structured, route)
        return _try_parse(last_text, route)


def _evidence_recovery_prompt(
    question: str, artifacts: RunArtifacts, route: AnalysisRoute
) -> str:
    evidence = artifacts.evidence_ledger[-route.evidence_hard_limit :]
    if route.response_language == "zh-CN":
        return (
            "主分析已经完成关键计算，但在最终交付前停止。请只根据下列证据整理最终答案，"
            "不要补造任何数字。证据不足的子问题必须明确说明。\n\n"
            f"用户问题：{question}\n\n"
            f"证据清单：{json.dumps(evidence, ensure_ascii=False, default=str)}\n\n"
            f"最后一段分析草稿：{artifacts.final_text[-4000:]}"
        )
    return (
        "The main analysis completed key calculations but stopped before delivery. "
        "Produce the final answer from the evidence below without inventing values. "
        "State clearly when a subquestion lacks evidence.\n\n"
        f"User question: {question}\n\n"
        f"Evidence ledger: {json.dumps(evidence, ensure_ascii=False, default=str)}\n\n"
        f"Last analysis draft: {artifacts.final_text[-4000:]}"
    )


def _language_rewrite_prompt(payload: Dict[str, Any], route: AnalysisRoute) -> str:
    target = "简体中文" if route.response_language == "zh-CN" else "English"
    return (
        f"Rewrite the following structured analytical answer in {target}. Preserve every "
        "number, qualification, filename, column name, unit, and schema field. Do not add "
        "new claims and do not call tools. Return the complete schema object.\n\n"
        + json.dumps(payload, ensure_ascii=False, default=str)
    )


async def _apply_quality_review(payload, question, folder, cfg, route, artifacts, emitter):
    ledger = emitter.quality_ledger
    if ledger is None:
        return payload
    audit = ledger.audit(payload)
    quality_dir = cfg.savedir_for_flag(Path(folder).name) / "quality" / emitter.analysis_id / f"attempt-{emitter.attempt_id}"
    quality_dir.mkdir(parents=True, exist_ok=True)
    (quality_dir / "evidence.json").write_text(json.dumps(ledger.records, ensure_ascii=False), encoding="utf-8")
    (quality_dir / "before.json").write_text(json.dumps({"payload": payload, "audit": audit}, ensure_ascii=False), encoding="utf-8")
    repair_status, repair_result_status = "not_needed", None
    if audit["issues"]:
        primary_status = dict(artifacts.result_status)
        repair_status = "attempted"
        prompt = ("Repair only the identified report/check inconsistencies using the supplied evidence. "
                  "Do not call tools, invent evidence, delete substantive findings to evade checks, "
                  "or change scope to make a value fit. Keep the user's requested coverage. "
                  "Unavailable claims must be disclosed as limitations. Return the full output schema.\n"
                  + "User question: " + question + "\n"
                  + json.dumps(ledger.repair_context(payload, audit), ensure_ascii=False, default=str))
        try:
            repaired = await _run_no_tool_structured(prompt=prompt, cfg=cfg, route=route, artifacts=artifacts, emitter=emitter)
            repair_result_status = dict(artifacts.result_status)
            repair_status = "no_valid_output"
            if repaired is not None and str(repaired.get("answer") or "").strip():
                candidate = ledger.audit(repaired)
                before_checks, after_checks = payload.get("analysis_checks") or {}, repaired.get("analysis_checks") or {}
                keeps_checks = all(len(after_checks.get(k, [])) >= len(before_checks.get(k, [])) for k in ("claims", "coverage"))
                if keeps_checks and len(candidate["issues"]) <= len(audit["issues"]):
                    payload = repaired
                    artifacts.repaired = True
                    repair_status = "returned"
                else:
                    repair_status = "rejected_regression"
                (quality_dir / "repair_candidate.json").write_text(json.dumps({"payload": repaired, "audit": candidate}, ensure_ascii=False), encoding="utf-8")
        except Exception as exc:
            repair_result_status = dict(artifacts.result_status)
            repair_status = f"failed:{type(exc).__name__}"
        finally:
            # Optional review failure must not cause the primary valid trial to
            # be discarded/retried; usage from the review remains accumulated.
            artifacts.result_status = primary_status
    final_audit = ledger.audit(payload)
    artifacts.quality_audit = {"mode": "checked", "before": audit, "after": final_audit,
                               "repair_status": repair_status, "repair_result_status": repair_result_status,
                               "artifact_path": str(quality_dir)}
    (quality_dir / "after.json").write_text(json.dumps({"payload": payload, "audit": final_audit,
                                                        "repair_status": repair_status}, ensure_ascii=False), encoding="utf-8")
    return payload


async def run_orchestrator(
    folder: str,
    question: str,
    meta: Dict[str, Any],
    inputs: List[Dict[str, Any]],
    cfg: RunConfig,
    route: AnalysisRoute,
    progress_callback: Optional[ProgressCallback] = None,
) -> Tuple[Dict[str, Any], RunArtifacts]:
    artifacts = RunArtifacts(route=route.to_dict())
    emitter = _ProgressEmitter(
        artifacts,
        progress_callback,
        analysis_id=route.analysis_id or None,
        attempt_id=route.attempt_id,
        parent_attempt_id=route.parent_attempt_id,
        response_language=route.response_language,
    )
    route_titles = {
        "zh-CN": {
            "quick": "已选择快速分析",
            "standard": "已选择标准分析",
            "expanded": "已选择扩展分析",
        },
        "en": {
            "quick": "Quick analysis selected",
            "standard": "Standard analysis selected",
            "expanded": "Expanded analysis selected",
        },
    }
    emitter.emit(
        phase="route",
        status="completed",
        title=route_titles[route.response_language][route.execution_mode],
        detail=route.reason,
        route=route.mode,
        execution_mode=route.execution_mode,
        delivery_mode=route.delivery_mode,
        response_type=route.response_type,
        source_count=route.source_count,
        recovered=bool(route.parent_attempt_id),
    )

    started = time.perf_counter()
    emitter.emit(
        phase="prepare",
        status="started",
        title=("正在准备分析上下文" if route.response_language == "zh-CN" else "Preparing analysis context"),
        detail=(
            f"已识别 {len(inputs)} 个数据源"
            if route.response_language == "zh-CN"
            else f"Identified {len(inputs)} data sources"
        ),
    )
    options = _build_options(cfg, route, emitter, workspace_root=folder)
    artifacts.phase_timings["prepare_ms"] = int((time.perf_counter() - started) * 1000)
    emitter.emit(
        phase="prepare",
        status="completed",
        title=("分析上下文已准备" if route.response_language == "zh-CN" else "Analysis context is ready"),
        detail=(
            "将围绕用户问题执行关键计算"
            if route.response_language == "zh-CN"
            else "Key calculations will focus on the user's question"
        ),
    )

    run_started = time.perf_counter()
    payload: Optional[Dict[str, Any]] = None
    async with ClaudeSDKClient(options=options) as client:
        await client.query(_build_user_prompt(folder, question, meta, inputs, route))
        last_text, result = await _drain(client, artifacts, emitter)
        artifacts.final_text = last_text or str(getattr(result, "result", "") or "")
        _merge_result(artifacts, result)

        result_error = _result_error(result)
        if result_error:
            if _is_max_turns_error(result_error):
                if artifacts.evidence_ledger:
                    emitter.emit(
                        phase="recover",
                        status="running",
                        title=(
                            "正在整理已有分析结果"
                            if route.response_language == "zh-CN"
                            else "Organizing the available analysis results"
                        ),
                        detail=(
                            "关键计算已经完成，正在仅基于现有证据生成回答"
                            if route.response_language == "zh-CN"
                            else "Key calculations are complete; the answer is being synthesized from existing evidence"
                        ),
                        reason_code="synthesis_only_recovery",
                        recovered=True,
                    )
                    payload = await _run_no_tool_structured(
                        prompt=_evidence_recovery_prompt(question, artifacts, route),
                        cfg=cfg,
                        route=route,
                        artifacts=artifacts,
                        emitter=emitter,
                    )
                    if payload is None:
                        payload = _empty_payload(route)
                        evidence_text = "；".join(
                            str(item.get("summary") or "")
                            for item in artifacts.evidence_ledger[-6:]
                            if item.get("summary")
                        )
                        payload["answer"] = (
                            f"关键计算已经完成，但本次未能完整组织所有结论。当前已核对的证据包括：{evidence_text}。"
                            if route.response_language == "zh-CN"
                            else f"Key calculations completed, but the full answer could not be organized. Verified evidence includes: {evidence_text}."
                        )
                        payload["summary"] = payload["answer"][:240]
                        payload["limitations"] = [
                            "部分子问题需要进一步核对后才能给出可靠判断。"
                            if route.response_language == "zh-CN"
                            else "Some subquestions need further verification before a reliable conclusion."
                        ]
                else:
                    raise AnalysisRecoveryRequired(
                        result_error,
                        kind="max_turns_no_evidence",
                        artifacts=artifacts,
                    )
            else:
                kind = "provider" if re.search(
                    r"api|401|403|429|quota|billing|auth|connection|timeout|rate",
                    result_error,
                    re.I,
                ) else "execution"
                raise AnalysisRecoveryRequired(
                    result_error, kind=kind, artifacts=artifacts
                )

        if payload is None:
            structured = getattr(result, "structured_output", None) if result else None
            if isinstance(structured, dict):
                payload = _normalize_payload(structured, route)
            else:
                payload = _try_parse(artifacts.final_text, route)

    artifacts.phase_timings["agent_ms"] = int((time.perf_counter() - run_started) * 1000)
    if emitter.first_tool_at is not None:
        artifacts.phase_timings["time_to_first_tool_ms"] = int(
            (emitter.first_tool_at - emitter.started) * 1000
        )
    if emitter.synthesis_started_at is not None:
        artifacts.phase_timings["synthesis_ms"] = int(
            (time.perf_counter() - emitter.synthesis_started_at) * 1000
        )
    for phase in {str(metric.get("phase")) for metric in artifacts.tool_metrics}:
        phase_metrics = [
            metric for metric in artifacts.tool_metrics if metric.get("phase") == phase
        ]
        starts = [
            int(metric["started_elapsed_ms"])
            for metric in phase_metrics
            if metric.get("started_elapsed_ms") is not None
        ]
        ends = [
            int(metric["ended_elapsed_ms"])
            for metric in phase_metrics
            if metric.get("ended_elapsed_ms") is not None
        ]
        if starts and ends:
            artifacts.phase_timings[f"{phase}_window_ms"] = max(ends) - min(starts)
    if payload is None:
        artifacts.parse_error = "structured output unavailable"
        if not artifacts.evidence_ledger:
            raise AnalysisRecoveryRequired(
                "structured output unavailable",
                kind="no_evidence",
                artifacts=artifacts,
            )
        payload = _empty_payload(route)
        payload["answer"] = artifacts.final_text.strip() or (
            "关键计算已经完成，但回答格式需要进一步整理。"
            if route.response_language == "zh-CN"
            else "Key calculations completed, but the answer format needs further organization."
        )
        payload["summary"] = payload["answer"][:240]

    if _language_mismatch(payload, route.response_language):
        emitter.emit(
            phase="synthesize",
            status="running",
            title=(
                "正在统一回答语言"
                if route.response_language == "zh-CN"
                else "Aligning the response language"
            ),
            detail=(
                "保留数字、文件名和字段名不变"
                if route.response_language == "zh-CN"
                else "Numbers, filenames, and field names will be preserved"
            ),
            reason_code="language_rewrite",
            recovered=True,
        )
        rewritten = await _run_no_tool_structured(
            prompt=_language_rewrite_prompt(payload, route),
            cfg=cfg,
            route=route,
            artifacts=artifacts,
            emitter=emitter,
        )
        if rewritten is not None:
            payload = rewritten
            artifacts.repaired = True

    payload = await _apply_quality_review(payload, question, folder, cfg, route, artifacts, emitter)

    emitter.emit(
        phase="synthesize",
        status="completed",
        title=("回答已完成" if route.response_language == "zh-CN" else "Answer completed"),
        detail=payload.get("summary", "")[:180],
        response_type=payload.get("response_type"),
    )
    artifacts.phase_timings["total_orchestrator_ms"] = int(
        (time.perf_counter() - started) * 1000
    )
    return payload, artifacts
