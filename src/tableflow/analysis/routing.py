"""Deterministic planning for the analysis stage.

Execution depth and delivery format are deliberately independent.  A broad
question may need an expanded execution while still returning a chat answer;
only an explicit report request enables report delivery.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, replace
from typing import Any, Iterable


TABULAR_TOOLS = (
    "mcp__insight__describe_table",
    "mcp__insight__list_columns",
    "mcp__insight__list_sheets",
    "mcp__insight__pandas_query",
    "mcp__insight__groupby_agg",
    "mcp__insight__value_counts",
    "mcp__insight__topk",
    "mcp__insight__corr",
    "mcp__insight__time_series",
)
SQLITE_TOOLS = (
    "mcp__insight__list_sqlite_tables",
    "mcp__insight__read_sqlite_table",
)
TEXT_TOOLS = ("mcp__insight__read_text_file",)
IMAGE_TOOLS = (
    "mcp__insight__describe_image",
    "mcp__insight__extract_image_table",
    "mcp__insight__image_metadata",
)

_REPORT_RE = re.compile(
    r"报告|汇报材料|研究报告|分析报告|完整报告|正式报告|"
    r"report|executive brief|presentation-ready",
    re.I,
)
_BROAD_RE = re.compile(
    r"分析一下|初步分析|做个分析|数据分析|洞察|有什么发现|总结一下|整体情况|"
    r"analy[sz]e (?:this|the data)|insights?|explore|overview|summari[sz]e",
    re.I,
)
_QUICK_MODIFIER_RE = re.compile(
    r"简单|简要|快速|初步|大致|quick|brief|simple|initial",
    re.I,
)
_DIRECT_RE = re.compile(
    r"多少|几(?:个|条|行)|平均|均值|总计|合计|占比|比例|最大|最小|最高|最低|"
    r"前\s*\d+|top\s*\d+|排名|列出|哪一|是否|是什么|是多少|"
    r"count|average|mean|sum|total|share|ratio|max|min|highest|lowest|which|what is|how many",
    re.I,
)
_EXPLANATORY_RE = re.compile(
    r"对比|比较|差异|相比|关联|相关|关系|影响因素|驱动|原因|为什么|趋势|跨表|跨文件|"
    r"compare|versus|\bvs\.?\b|difference|relationship|correlation|driver|why|trend|across",
    re.I,
)
_CJK_RE = re.compile(r"[\u3400-\u9fff]")

_LEGACY_MODE = {"quick": "direct", "standard": "focused", "expanded": "deep"}
_ROUTE_REASON = {
    "single_metric": {
        "zh-CN": "问题目标单一，可用少量定向计算回答",
        "en": "The question has one concrete target and needs only a few calculations",
    },
    "multi_question_single_source": {
        "zh-CN": "问题包含多个相关子问题，需要统一口径下的定向分析",
        "en": "The request contains several related questions that need a consistent analysis",
    },
    "explanatory_analysis": {
        "zh-CN": "问题需要比较、关系分析或解释性核验",
        "en": "The question needs comparison, relationship analysis, or explanatory checks",
    },
    "broad_multi_source": {
        "zh-CN": "开放式问题涉及多个数据源，需要更完整的跨源分析",
        "en": "The open-ended request spans multiple sources and needs broader validation",
    },
    "heterogeneous_sources": {
        "zh-CN": "异构数据源需要分工读取和跨源核验",
        "en": "Heterogeneous sources need separate inspection and cross-source validation",
    },
    "explicit_report": {
        "zh-CN": "用户明确要求正式报告交付",
        "en": "The user explicitly requested a formal report",
    },
    "quick_overview": {
        "zh-CN": "用户要求简要查看，采用标准分析控制范围",
        "en": "The user requested a brief overview, so the scope is kept focused",
    },
}


def detect_response_language(question: str) -> str:
    """Detect the response language from the current request only."""

    text = question or ""
    cjk = len(_CJK_RE.findall(text))
    latin_words = len(re.findall(r"[A-Za-z]{2,}", text))
    return "zh-CN" if cjk >= max(1, latin_words) else "en"


def split_subquestions(question: str) -> tuple[str, ...]:
    """Extract a small, stable list of user-facing analytical subquestions."""

    text = " ".join((question or "").split()).strip()
    if not text:
        return ()
    chunks = re.split(r"(?<=[？?。；;])\s*|\n+", text)
    out: list[str] = []
    for chunk in chunks:
        value = chunk.strip(" \t\r\n。；;")
        if value and value not in out:
            out.append(value)
    return tuple(out[:6]) or (text,)


@dataclass(frozen=True)
class AnalysisRoute:
    execution_mode: str  # quick | standard | expanded
    delivery_mode: str  # chat | report
    response_type: str  # direct_answer | brief_analysis | analysis_report
    response_language: str  # zh-CN | en
    reason_code: str
    reason: str
    report_required: bool
    allowed_tools: tuple[str, ...]
    max_turns: int
    reserved_synthesis_turns: int
    subagent_max_turns: int
    evidence_soft_limit: int
    evidence_hard_limit: int
    effort: str
    source_count: int
    categories: tuple[str, ...]
    subquestions: tuple[str, ...]
    analysis_id: str = ""
    attempt_id: int = 1
    parent_attempt_id: int | None = None
    escalation_reason: str | None = None

    @property
    def mode(self) -> str:
        """Backward-compatible name used by older SDK consumers."""

        return _LEGACY_MODE[self.execution_mode]

    @property
    def tool_budget(self) -> int:
        """Backward-compatible alias for the evidence hard limit."""

        return self.evidence_hard_limit

    def with_attempt(
        self,
        *,
        analysis_id: str,
        attempt_id: int,
        parent_attempt_id: int | None = None,
        escalation_reason: str | None = None,
    ) -> "AnalysisRoute":
        return replace(
            self,
            analysis_id=analysis_id,
            attempt_id=attempt_id,
            parent_attempt_id=parent_attempt_id,
            escalation_reason=escalation_reason,
        )

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["mode"] = self.mode
        payload["tool_budget"] = self.tool_budget
        return payload


def _categories(inputs: Iterable[dict[str, Any]]) -> tuple[str, ...]:
    values = {
        str(item.get("category") or item.get("type") or "").strip().lower()
        for item in inputs
    }
    values.discard("")
    return tuple(sorted(values))


def _tool_candidates(categories: tuple[str, ...], *, expanded: bool) -> tuple[str, ...]:
    tools: list[str] = []
    if "tabular" in categories:
        tools.extend(TABULAR_TOOLS)
    if "sqlite" in categories:
        tools.extend(SQLITE_TOOLS)
    if "text" in categories:
        tools.extend(TEXT_TOOLS)
    if "image" in categories:
        tools.extend(IMAGE_TOOLS)
    if not tools:
        tools.append("mcp__insight__list_flag_inputs")
    if expanded:
        tools.extend(("Agent", "Task"))
    return tuple(dict.fromkeys(tools))


def _limits(execution_mode: str, subquestion_count: int) -> tuple[int, int, int, int, int, str]:
    if execution_mode == "quick":
        return 3, 5, 9, 2, 0, "low"
    if execution_mode == "standard":
        soft = min(12, 4 + 2 * max(1, subquestion_count))
        return soft, min(16, soft + 4), 18, 3, 0, "medium"
    soft = min(24, 14 + 2 * max(1, subquestion_count))
    return soft, min(32, soft + 8), 26, 4, 7, "high"


def plan_analysis(
    question: str,
    inputs: list[dict[str, Any]],
    *,
    output_mode: str = "auto",
    execution_mode: str | None = None,
) -> AnalysisRoute:
    """Build an immutable plan without spending another model call."""

    text = (question or "").strip()
    language = detect_response_language(text)
    categories = _categories(inputs)
    source_count = len(inputs)
    subquestions = split_subquestions(text)
    explicit_report = output_mode == "report" or bool(_REPORT_RE.search(text))
    broad = not text or bool(_BROAD_RE.search(text))
    quick_modifier = bool(_QUICK_MODIFIER_RE.search(text))
    direct = bool(_DIRECT_RE.search(text)) and not broad
    explanatory = bool(_EXPLANATORY_RE.search(text))
    heterogeneous = len(categories) > 1

    delivery_mode = "report" if explicit_report else "chat"
    if execution_mode is not None:
        selected_mode = execution_mode
        reason_code = "broad_multi_source" if execution_mode == "expanded" else "explanatory_analysis"
    elif heterogeneous and (broad or explanatory or source_count > 2):
        selected_mode = "expanded"
        reason_code = "heterogeneous_sources"
    elif broad and source_count > 1 and not quick_modifier:
        selected_mode = "expanded"
        reason_code = "broad_multi_source"
    elif len(subquestions) > 1:
        selected_mode = "standard"
        reason_code = "multi_question_single_source"
    elif direct and not explanatory:
        selected_mode = "quick"
        reason_code = "single_metric"
    else:
        selected_mode = "standard"
        reason_code = "quick_overview" if quick_modifier else "explanatory_analysis"

    if explicit_report and reason_code == "single_metric":
        selected_mode = "standard"
        reason_code = "explicit_report"

    response_type = (
        "analysis_report"
        if delivery_mode == "report"
        else "direct_answer"
        if selected_mode == "quick"
        else "brief_analysis"
    )
    soft, hard, max_turns, reserved, subagent_turns, effort = _limits(
        selected_mode, len(subquestions)
    )
    reason = _ROUTE_REASON[reason_code][language]
    return AnalysisRoute(
        execution_mode=selected_mode,
        delivery_mode=delivery_mode,
        response_type=response_type,
        response_language=language,
        reason_code=reason_code,
        reason=reason,
        report_required=delivery_mode == "report",
        allowed_tools=_tool_candidates(categories, expanded=selected_mode == "expanded"),
        max_turns=max_turns,
        reserved_synthesis_turns=reserved,
        subagent_max_turns=subagent_turns,
        evidence_soft_limit=soft,
        evidence_hard_limit=hard,
        effort=effort,
        source_count=source_count,
        categories=categories,
        subquestions=subquestions,
    )


def apply_execution_budget(route: AnalysisRoute, profile: str) -> AnalysisRoute:
    if profile == "balanced":
        return route
    if profile != "extended":
        raise ValueError("unknown execution budget profile")
    soft, hard, turns = {"quick": (6, 10, 14), "standard": (16, 24, 30), "expanded": (28, 40, 40)}[route.execution_mode]
    return replace(route, evidence_soft_limit=max(soft, route.evidence_soft_limit),
                   evidence_hard_limit=max(hard, route.evidence_hard_limit),
                   max_turns=max(turns, route.max_turns))


def upgrade_execution(route: AnalysisRoute, inputs: list[dict[str, Any]]) -> AnalysisRoute | None:
    """Return the next execution plan while preserving language and delivery."""

    next_mode = {"quick": "standard", "standard": "expanded"}.get(route.execution_mode)
    if next_mode is None:
        return None
    upgraded = plan_analysis(
        "？".join(route.subquestions),
        inputs,
        output_mode="report" if route.delivery_mode == "report" else "auto",
        execution_mode=next_mode,
    )
    return replace(
        upgraded,
        response_language=route.response_language,
        delivery_mode=route.delivery_mode,
        response_type=("analysis_report" if route.delivery_mode == "report" else "brief_analysis"),
        report_required=route.report_required,
        subquestions=route.subquestions,
    )
