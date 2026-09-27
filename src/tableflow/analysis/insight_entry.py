"""Public entry-point for the dataflow_analysis framework.

Keeps the `InsightEntry.analyze_folder` interface while returning an adaptive,
question-led result:

    {
      "response_type": "direct_answer | brief_analysis | analysis_report",
      "answer": "...",
      "key_findings": [],
      "summary": "",
      "detailed_appendix": {},
      "meta": {},
      "_meta": {}
    }
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from .agents.orchestrator import (
    AnalysisRecoveryRequired,
    RunArtifacts,
    run_orchestrator,
)
from .config import (
    DEFAULT_BASE_SAVEDIR,
    DEFAULT_FALLBACK_MODEL,
    DEFAULT_MAX_TURNS,
    DEFAULT_MODEL,
    DEFAULT_PERMISSION_MODE,
    DEFAULT_SUBAGENT_MAX_TURNS,
    RunConfig,
)
from .utils.data_reader import folder_signature, list_inputs, resolve_flag_dir
from .routing import AnalysisRoute, apply_execution_budget, plan_analysis, upgrade_execution
from tableflow.core.logging_setup import setup_logging

logger = logging.getLogger(__name__)


def _serialize_artifacts(artifacts: RunArtifacts) -> Dict[str, Any]:
    return {
        "analysis_id": artifacts.analysis_id,
        "attempt_id": artifacts.attempt_id,
        "parent_attempt_id": artifacts.parent_attempt_id,
        "response_language": artifacts.response_language,
        "tool_calls": list(artifacts.tool_calls),
        "tool_call_count": len(artifacts.tool_calls),
        "usage": dict(artifacts.usage),
        "cost_usd": float(artifacts.cost_usd),
        "duration_ms": int(artifacts.duration_ms),
        "duration_api_ms": int(artifacts.duration_api_ms),
        "num_turns": int(artifacts.num_turns),
        "repaired": bool(artifacts.repaired),
        "parse_error": artifacts.parse_error,
        "result_status": dict(artifacts.result_status),
        "final_text_chars": len(artifacts.final_text or ""),
        "route": dict(artifacts.route),
        "runtime_config": dict(artifacts.runtime_config),
        "phase_timings": dict(artifacts.phase_timings),
        "tool_metrics": list(artifacts.tool_metrics),
        "tool_errors": list(artifacts.tool_errors),
        "evidence_count": len(artifacts.evidence_ledger),
        "evidence_ledger": [
            {
                key: value
                for key, value in item.items()
                if key not in {"code", "result"}
            }
            for item in artifacts.evidence_ledger
        ],
        "evidence_soft_limit_reached": artifacts.evidence_soft_limit_reached,
        "evidence_hard_limit_reached": artifacts.evidence_hard_limit_reached,
        "attempts": list(artifacts.attempts),
        "ttft_ms": artifacts.ttft_ms,
        "event_count": len(artifacts.events),
    }


def _merge_attempt_artifacts(
    earlier: list[RunArtifacts], current: RunArtifacts
) -> RunArtifacts:
    if not earlier:
        current.attempts = [
            {
                "attempt_id": current.attempt_id,
                "route": current.route,
                "evidence_count": len(current.evidence_ledger),
                "num_turns": current.num_turns,
            }
        ]
        return current
    all_attempts = [*earlier, current]
    current.events = [event for item in all_attempts for event in item.events]
    current.transcript = [entry for item in all_attempts for entry in item.transcript]
    current.tool_calls = [call for item in all_attempts for call in item.tool_calls]
    current.tool_metrics = [metric for item in all_attempts for metric in item.tool_metrics]
    current.tool_errors = [error for item in all_attempts for error in item.tool_errors]
    current.evidence_ledger = [entry for item in all_attempts for entry in item.evidence_ledger]
    current.cost_usd = sum(item.cost_usd for item in all_attempts)
    current.duration_ms = sum(item.duration_ms for item in all_attempts)
    current.duration_api_ms = sum(item.duration_api_ms for item in all_attempts)
    current.num_turns = sum(item.num_turns for item in all_attempts)
    usage: dict[str, Any] = {}
    for item in all_attempts:
        for key, value in item.usage.items():
            if isinstance(value, (int, float)):
                usage[key] = usage.get(key, 0) + value
    current.usage = usage
    current.evidence_soft_limit_reached = any(
        item.evidence_soft_limit_reached for item in all_attempts
    )
    current.evidence_hard_limit_reached = any(
        item.evidence_hard_limit_reached for item in all_attempts
    )
    current.attempts = [
        {
            "attempt_id": item.attempt_id,
            "parent_attempt_id": item.parent_attempt_id,
            "route": item.route,
            "evidence_count": len(item.evidence_ledger),
            "num_turns": item.num_turns,
            "parse_error": item.parse_error,
        }
        for item in all_attempts
    ]
    return current


def _looks_like_provider_error(error: str) -> bool:
    return bool(
        re.search(
            r"api|401|403|429|quota|billing|auth|key|connection|timeout|rate.limit",
            error or "",
            re.I,
        )
    )


def _should_upgrade(route: AnalysisRoute, kind: str) -> bool:
    if kind not in {"max_turns_no_evidence", "no_evidence"}:
        return False
    if route.execution_mode == "quick":
        return route.source_count > 0
    if route.execution_mode == "standard":
        return (
            route.source_count > 1
            or len(route.categories) > 1
            or len(route.subquestions) > 1
        )
    return False


_QUESTION_COLUMN_HINTS: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...] = (
    (
        ("区域", "地区", "城区", "曼哈顿"),
        ("region", "area", "district", "neighbourhood", "neighborhood"),
    ),
    (("房型", "整套", "单间", "合租"), ("room_type", "property_type")),
    (("价格", "房价", "定价"), ("price", "rate", "cost")),
    (("评论", "点评", "活跃度"), ("review", "reviews")),
    (("可用", "可订", "空置", "预订天数"), ("availability", "available", "booked")),
    (("收入", "营收", "成交额"), ("revenue", "income", "sales")),
)


def _format_file_size(size_bytes: int) -> str:
    if size_bytes >= 1024 * 1024:
        return f"{size_bytes / (1024 * 1024):.1f} MB"
    if size_bytes >= 1024:
        return f"{size_bytes / 1024:.1f} KB"
    return f"{size_bytes} B"


def _relevant_columns(question: str, columns: list[str]) -> list[str]:
    text = (question or "").lower()
    compact_text = re.sub(r"[\s_-]+", "", text)
    selected: list[str] = []
    for column in columns:
        lowered = column.lower()
        compact_column = re.sub(r"[\s_-]+", "", lowered)
        if lowered in text or (
            len(compact_column) >= 4 and compact_column in compact_text
        ):
            selected.append(column)
            continue
        for question_terms, column_terms in _QUESTION_COLUMN_HINTS:
            if any(term in text for term in question_terms) and any(
                term in lowered for term in column_terms
            ):
                selected.append(column)
                break
    return list(dict.fromkeys(selected))


def _input_context_observations(
    question: str,
    inputs: list[dict[str, Any]] | None,
    *,
    zh: bool,
) -> list[str]:
    """Build concrete, read-only context when the agent produced no evidence."""

    available = [item for item in (inputs or []) if item.get("path")]
    if not available:
        return []

    names = [
        str(item.get("name") or Path(str(item["path"])).name)
        for item in available
    ]
    total_size = sum(int(item.get("size_bytes") or 0) for item in available)
    source_summary = (
        f"已识别 {len(available)} 个数据源：{'、'.join(names[:3])}"
        f"{' 等' if len(names) > 3 else ''}（合计约 {_format_file_size(total_size)}）。"
        if zh
        else (
            f"Identified {len(available)} data source(s): {', '.join(names[:3])}"
            f"{' and others' if len(names) > 3 else ''} "
            f"(about {_format_file_size(total_size)} total)."
        )
    )
    observations = [source_summary]

    first_tabular = next(
        (item for item in available if str(item.get("category") or "") == "tabular"),
        None,
    )
    if first_tabular is None:
        return observations

    path = Path(str(first_tabular["path"]))
    try:
        import pandas as pd

        suffix = path.suffix.lower()
        size_bytes = int(first_tabular.get("size_bytes") or path.stat().st_size)
        load_full = size_bytes <= 25 * 1024 * 1024
        nrows = None if load_full else 2000
        if suffix == ".csv":
            frame = pd.read_csv(path, nrows=nrows, low_memory=False)
        elif suffix in {".xlsx", ".xls"}:
            frame = pd.read_excel(path, nrows=nrows)
        elif suffix == ".parquet" and load_full:
            frame = pd.read_parquet(path)
        elif suffix in {".json", ".jsonl", ".ndjson"}:
            lines = suffix in {".jsonl", ".ndjson"}
            if not load_full and not lines:
                return observations
            frame = pd.read_json(path, lines=lines, nrows=nrows if lines else None)
        else:
            return observations
    except Exception as exc:  # noqa: BLE001 - preliminary inspection is best-effort
        logger.debug("preliminary input inspection skipped for %s: %s", path, exc)
        return observations

    columns = [str(column) for column in frame.columns]
    row_label = str(len(frame)) if load_full else f"至少 {len(frame)}"
    observations.append(
        (
            f"{path.name} 已成功读取，共 {row_label} 行、{len(columns)} 列。"
            if zh
            else f"{path.name} was read successfully with {row_label} rows and {len(columns)} columns."
        )
    )

    relevant = _relevant_columns(question, columns)
    shown = relevant[:8] if relevant else columns[:8]
    if shown:
        observations.append(
            (
                f"已确认与问题相关的可用字段：{'、'.join(shown)}。"
                if relevant and zh
                else f"当前可见字段包括：{'、'.join(shown)}。"
                if zh
                else f"Relevant available columns: {', '.join(shown)}."
                if relevant
                else f"Visible columns include: {', '.join(shown)}."
            )
        )

    categorical_details: list[str] = []
    for column in relevant[:8]:
        series = frame[column].dropna()
        if series.empty or series.nunique(dropna=True) > 12:
            continue
        values = [str(value) for value in series.astype(str).drop_duplicates().head(6)]
        if values:
            categorical_details.append(f"{column} = {', '.join(values)}")
    if categorical_details:
        observations.append(
            (
                f"数据中已看到可用的分组值：{'；'.join(categorical_details[:3])}。"
                if zh
                else f"Available grouping values include: {'; '.join(categorical_details[:3])}."
            )
        )
    return observations[:4]


def _needs_input_payload(
    question: str,
    route: AnalysisRoute,
    *,
    kind: str,
    error: str = "",
    artifacts: RunArtifacts | None = None,
    inputs: list[dict[str, Any]] | None = None,
) -> Dict[str, Any]:
    token = uuid.uuid4().hex
    zh = route.response_language == "zh-CN"
    business_metric = bool(
        re.search(r"生意最好|经营最好|业务最好|best business|best-performing", question, re.I)
    )
    if business_metric:
        prompt = "你希望用哪个指标代表“生意最好”？" if zh else "Which metric should represent ‘best business performance’?"
        reason = (
            "当前问题没有指定收入、订单量或入住率等经营口径；直接替你选择可能改变结论。"
            if zh
            else "The request does not define revenue, bookings, occupancy, or another business metric, so choosing one automatically could change the conclusion."
        )
        options = [
            {
                "id": "reviews_proxy",
                "label": "使用评论活跃度" if zh else "Use review activity",
                "description": (
                    "以评论数量和评论频率作为需求活跃度代理"
                    if zh
                    else "Use review count and frequency as a demand-activity proxy"
                ),
            },
            {
                "id": "listing_price_proxy",
                "label": "使用房源与价格" if zh else "Use listings and price",
                "description": (
                    "综合房源数量、价格和可订天数判断市场热度"
                    if zh
                    else "Combine listing count, price, and availability as a market-heat proxy"
                ),
            },
            {
                "id": "upload_business_data",
                "label": "补充经营数据" if zh else "Add business data",
                "description": (
                    "补充订单量、入住率或收入字段后再判断"
                    if zh
                    else "Provide bookings, occupancy, or revenue fields before deciding"
                ),
            },
        ]
    elif kind == "provider" or _looks_like_provider_error(error):
        prompt = "分析服务暂时无法继续，你希望怎么处理？" if zh else "The analysis service cannot continue right now. What would you like to do?"
        reason = (
            "数据没有被判定为分析失败；当前更像是连接、鉴权或服务可用性问题。"
            if zh
            else "The data was not judged to have failed; this appears to be a connection, authentication, or service-availability issue."
        )
        options = [
            {"id": "retry", "label": "重新尝试" if zh else "Retry", "description": "保留当前问题和文件重新执行" if zh else "Retry with the same question and files"},
            {"id": "check_config", "label": "检查 API 配置" if zh else "Check API settings", "description": "检查 API Key、地址和账户额度" if zh else "Check the API key, endpoint, and account quota"},
        ]
    elif route.source_count == 0:
        prompt = "需要哪些数据来继续分析？" if zh else "Which data should be used to continue?"
        reason = "当前没有可读取的数据文件。" if zh else "No readable data file is currently available."
        options = [
            {"id": "select_files", "label": "重新选择文件" if zh else "Select files", "description": "在左侧勾选本次要分析的文件" if zh else "Select the files to analyze"},
            {"id": "upload_files", "label": "上传新文件" if zh else "Upload files", "description": "上传包含所需字段的数据" if zh else "Upload data containing the required fields"},
        ]
    else:
        prompt = "关键计算尚未完成，你希望下一步怎么继续？" if zh else "The key calculation is not complete. How should the analysis continue?"
        reason = (
            "已确认数据范围，但不会把未完成的计算方向写成结论；你可以直接沿用当前问题重试，或先只回答可直接验证的部分。"
            if zh
            else "The data scope is known, but incomplete calculations will not be presented as findings. You can retry the current question or first answer only the directly verifiable part."
        )
        options = [
            {"id": "retry_current", "label": "按当前问题继续" if zh else "Retry current question", "description": "沿用现有数据、指标和问题重新计算" if zh else "Retry with the current data, metrics, and question"},
            {"id": "verifiable_only", "label": "先回答可验证部分" if zh else "Answer verifiable part", "description": "先给出描述性比较，不扩展为因果结论" if zh else "Give a descriptive comparison without extending it into a causal claim"},
            {"id": "select_other_files", "label": "补充或更换数据" if zh else "Use other data", "description": "改用包含关键字段的数据后再分析" if zh else "Continue with data containing the required fields"},
        ]
    evidence_observations = [
        str(item.get("summary") or "").strip()
        for item in ((artifacts.evidence_ledger if artifacts else [])[-4:])
        if str(item.get("summary") or "").strip()
    ]
    context_observations = _input_context_observations(
        question,
        inputs,
        zh=zh,
    )
    if business_metric:
        observations = [
            (
                "初步判断是：“生意最好”至少有两种不同口径——真实经营表现，或用评论、房源、价格与可订情况构造的市场活跃度代理；两种口径可能得到不同排序。"
                if zh
                else "The preliminary finding is that ‘best business performance’ has at least two distinct definitions: direct operating performance, or a market-activity proxy built from reviews, listings, price, and availability; the rankings may differ."
            ),
            (
                "在没有真实营收、成交量或访问量字段时，代理指标只能描述市场活跃度，不能直接等同于真实经营结果。"
                if zh
                else "These metrics describe market activity but cannot yet be treated as direct revenue, bookings, or website traffic."
            ),
            *context_observations,
            *evidence_observations,
        ]
    elif kind == "provider" and not evidence_observations:
        observations = [
            *context_observations,
            (
                "已经识别了本次问题和数据文件，但关键计算尚未完成，因此暂时没有可验证的数值结论。"
                if zh
                else "The question and data files were identified, but key calculations did not complete, so no verified numeric conclusion is available yet."
            )
        ]
    elif evidence_observations:
        observations = [*context_observations[:2], *evidence_observations]
    elif context_observations:
        target = route.subquestions[0] if route.subquestions else question
        observations = [
            *context_observations,
            (
                f"尚未完成“{target}”所需的分组、关系或显著性计算，所以目前只能确认数据可用性，不会提前判定方向或因果。"
                if zh
                else f"The grouping, relationship, or significance checks needed for '{target}' are not complete, so only data availability is established; direction or causality will not be asserted yet."
            )
        ]
    else:
        observations = [
            (
                "当前没有可读取的计算结果或字段摘要，因此暂不能给出数值结论。"
                if zh
                else "No readable calculation result or field summary is available yet, so no numeric conclusion can be given."
            )
        ]
    observations = list(dict.fromkeys(observations))[:6]
    preliminary_title = "先说目前的初步结果" if zh else "What the analysis has established so far"
    preliminary_summary = observations[0]
    bullets = "\n".join(f"- {item}" for item in observations)
    answer = (
        f"### {preliminary_title}\n\n{bullets}\n\n### 还需要你确认\n\n{prompt}\n\n{reason}"
        if zh
        else f"### {preliminary_title}\n\n{bullets}\n\n### One clarification is still needed\n\n{prompt}\n\n{reason}"
    )
    payload = {
        "status": "needs_input",
        "response_type": route.response_type,
        "answer": answer,
        "summary": prompt,
        "question_answers": [],
        "follow_up_suggestions": [],
        "key_findings": [],
        "supporting_details": [],
        "recommendations": [],
        "limitations": [reason],
        "synthesized_insights": [],
        "raw_insights": [],
        "detailed_appendix": {
            "analysis_plan": list(route.subquestions),
            "per_source": {},
            "image_findings": [],
            "cross_findings": [],
        },
        "needs_input": {
            "status": "needs_input",
            "question": prompt,
            "reason": reason,
            "options": options,
            "allow_free_text": True,
            "resume_token": token,
            "preliminary_result": {
                "title": preliminary_title,
                "summary": preliminary_summary,
                "observations": observations,
            },
        },
    }
    return payload


def _default_follow_up_suggestions(
    payload: Dict[str, Any], question: str, route: AnalysisRoute
) -> list[dict[str, str]]:
    existing = [
        item
        for item in (payload.get("follow_up_suggestions") or [])
        if isinstance(item, dict) and item.get("label") and item.get("question")
    ]
    if existing:
        return existing[:4]
    limitations = " ".join(str(item) for item in payload.get("limitations") or [])
    if not limitations:
        return []
    zh = route.response_language == "zh-CN"
    suggestions: list[dict[str, str]] = []
    if re.search(r"代理|proxy|营收|收入|成交|流量|浏览|occupancy|revenue|traffic", limitations, re.I):
        suggestions.extend(
            [
                {
                    "label": "验证真实经营表现" if zh else "Validate business performance",
                    "question": (
                        "如果补充收入、订单量或入住率字段，请重新判断哪些区域生意最好，并与当前代理指标结论进行对比。"
                        if zh
                        else "With revenue, bookings, or occupancy fields added, reassess which regions perform best and compare the result with the current proxy-based conclusion."
                    ),
                    "rationale": (
                        "把代理指标结论升级为真实经营指标验证"
                        if zh
                        else "Replace proxy-based conclusions with direct business metrics"
                    ),
                },
                {
                    "label": "拆解代理流量" if zh else "Break down the traffic proxy",
                    "question": (
                        "进一步按区域拆解房源数量、累计评论数、评论频率和空置天数，判断哪个因素最能解释当前的代理流量差异。"
                        if zh
                        else "Break down listing count, total reviews, review frequency, and availability by region to identify which factor best explains the current traffic proxy."
                    ),
                    "rationale": (
                        "明确代理指标由哪些可观测因素驱动"
                        if zh
                        else "Identify which observable factors drive the proxy"
                    ),
                },
            ]
        )
    if re.search(r"相关|因果|线性|correlation|causal|linear", limitations, re.I):
        suggestions.append(
            {
                "label": "检验非线性关系" if zh else "Test nonlinear relationships",
                "question": (
                    "进一步检验价格、评论数量和预订天数之间是否存在分段或非线性关系，并比较不同区域是否一致。"
                    if zh
                    else "Test whether price, review count, and booking-day variables have segmented or nonlinear relationships, and compare whether the pattern is consistent across regions."
                ),
                "rationale": (
                    "弱线性相关不代表不存在分段或局部关系"
                    if zh
                    else "Weak linear correlation can still hide segmented or local patterns"
                ),
            }
        )
    if not suggestions:
        first = route.subquestions[0] if route.subquestions else question
        suggestions.append(
            {
                "label": "补充数据后复核" if zh else "Recheck with more data",
                "question": (
                    f"针对“{first}”，补充限制中提到的缺失字段后重新分析，并对比结论是否发生变化。"
                    if zh
                    else f"For '{first}', add the fields mentioned in the limitations, rerun the analysis, and compare whether the conclusion changes."
                ),
                "rationale": (
                    "直接验证当前结论对数据限制是否敏感"
                    if zh
                    else "Test how sensitive the conclusion is to the current data limitation"
                ),
            }
        )
    deduped: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in suggestions:
        key = item["question"].strip()
        if key and key not in seen:
            seen.add(key)
            deduped.append(item)
    return deduped[:4]


def _enrich_with_provenance(
    payload: Dict[str, Any],
    artifacts: RunArtifacts,
    question: str,
    route: AnalysisRoute,
) -> None:
    traces = [dict(item) for item in artifacts.evidence_ledger if item.get("evidence_id")]
    payload["evidence_traces"] = traces
    zh = route.response_language == "zh-CN"
    plan_steps = [
        str(item).strip()
        for item in (
            (payload.get("detailed_appendix") or {}).get("analysis_plan") or []
        )
        if str(item).strip()
    ]
    actual_steps: list[dict[str, Any]] = []
    seen_explanations: set[str] = set()
    for trace in traces:
        explanation = str(trace.get("explanation") or trace.get("summary") or "").strip()
        if not explanation or explanation in seen_explanations:
            continue
        seen_explanations.add(explanation)
        actual_steps.append(
            {
                "title": str(trace.get("title") or "关键计算"),
                "description": explanation,
                "evidence_refs": [str(trace["evidence_id"])],
            }
        )
    payload["analysis_logic"] = {
        "summary": (
            f"本次分析围绕 {len(route.subquestions) or 1} 个问题展开：先确认数据结构和字段含义，"
            f"再完成 {len(traces)} 项只读计算，最后把事实、代理指标和限制条件分开解释。"
            if zh
            else f"The analysis addressed {len(route.subquestions) or 1} question(s): it first checked data structure and field meaning, then completed {len(traces)} read-only calculations, and finally separated observed facts, proxy metrics, and limitations."
        ),
        "planned_steps": plan_steps,
        "actual_steps": actual_steps,
    }
    fallback_refs = [str(item["evidence_id"]) for item in traces[-3:]]

    def _tokens(text: str) -> set[str]:
        lowered = text.lower()
        values = set(re.findall(r"[a-z_][a-z0-9_]{1,}|\d+(?:\.\d+)?", lowered))
        for chunk in re.findall(r"[\u3400-\u9fff]{2,}", lowered):
            values.update(chunk[index : index + 2] for index in range(len(chunk) - 1))
        return values

    def _best_refs(text: str, sources: set[str] | None = None) -> list[str]:
        wanted = _tokens(text)
        ranked: list[tuple[int, int, str]] = []
        for index, trace in enumerate(traces):
            haystack = " ".join(
                [
                    str(trace.get("title") or ""),
                    str(trace.get("summary") or ""),
                    json.dumps(trace.get("tool_input") or {}, ensure_ascii=False, default=str),
                ]
            )
            score = len(wanted & _tokens(haystack))
            if sources and Path(str(trace.get("source") or "")).name in sources:
                score += 20
            if score > 0:
                ranked.append((score, index, str(trace["evidence_id"])))
        ranked.sort(reverse=True)
        return [item[2] for item in ranked[:4]] or fallback_refs

    for item in payload.get("key_findings") or []:
        if not isinstance(item, dict):
            continue
        sources = {Path(str(source)).name for source in item.get("sources") or []}
        context = " ".join(
            [
                str(item.get("title") or ""),
                str(item.get("finding") or ""),
                *[str(value) for value in item.get("evidence") or []],
            ]
        )
        item["evidence_refs"] = _best_refs(context, sources)
    for item in payload.get("question_answers") or []:
        if isinstance(item, dict):
            context = " ".join(
                [
                    str(item.get("question") or ""),
                    str(item.get("answer") or ""),
                    *[str(value) for value in item.get("evidence") or []],
                ]
            )
            item["evidence_refs"] = _best_refs(context)
    payload["follow_up_suggestions"] = _default_follow_up_suggestions(
        payload, question, route
    )


def _persist_evidence(savedir: Path, artifacts: RunArtifacts) -> None:
    if not artifacts.evidence_ledger:
        return
    evidence_root = savedir / "evidence" / (artifacts.analysis_id or "latest")
    evidence_root.mkdir(parents=True, exist_ok=True)
    index: list[dict[str, Any]] = []
    for trace in artifacts.evidence_ledger:
        evidence_id = str(trace.get("evidence_id") or "").strip()
        if not evidence_id:
            continue
        trace_dir = evidence_root / evidence_id
        trace_dir.mkdir(parents=True, exist_ok=True)
        code_path = trace_dir / "code.py"
        result_path = trace_dir / "result.json"
        metadata_path = trace_dir / "metadata.json"
        code_path.write_text(str(trace.get("code") or ""), encoding="utf-8")
        result_path.write_text(
            json.dumps(trace.get("result"), ensure_ascii=False, indent=2, default=str),
            encoding="utf-8",
        )
        metadata = {
            key: value
            for key, value in trace.items()
            if key not in {"code", "result"}
        }
        metadata.update(
            {
                "code_path": str(code_path.relative_to(savedir)),
                "result_path": str(result_path.relative_to(savedir)),
            }
        )
        metadata_path.write_text(
            json.dumps(metadata, ensure_ascii=False, indent=2, default=str),
            encoding="utf-8",
        )
        index.append(metadata)
    (evidence_root / "index.json").write_text(
        json.dumps(index, ensure_ascii=False, indent=2, default=str),
        encoding="utf-8",
    )


def _persist(savedir: Path, payload: Dict[str, Any], artifacts: RunArtifacts) -> None:
    savedir.mkdir(parents=True, exist_ok=True)
    try:
        with open(savedir / "result.json", "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2, default=str)
        with open(savedir / "transcript.json", "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "transcript": artifacts.transcript,
                    "final_text": artifacts.final_text,
                    "tool_calls": artifacts.tool_calls,
                },
                fh,
                ensure_ascii=False,
                indent=2,
                default=str,
            )
        with open(savedir / "usage.json", "w", encoding="utf-8") as fh:
            json.dump(
                _serialize_artifacts(artifacts), fh, ensure_ascii=False, indent=2
            )
        with open(savedir / "events.json", "w", encoding="utf-8") as fh:
            json.dump(artifacts.events, fh, ensure_ascii=False, indent=2, default=str)
    except Exception as exc:
        logger.warning("persist failed: %s", exc)


class InsightEntry:
    """Drop-in replacement for the legacy LangGraph-based InsightEntry."""

    def __init__(
        self,
        model_name: str = DEFAULT_MODEL,
        base_savedir: str = DEFAULT_BASE_SAVEDIR,
        fallback_model: Optional[str] = DEFAULT_FALLBACK_MODEL,
        max_turns: int = DEFAULT_MAX_TURNS,
        subagent_max_turns: int = DEFAULT_SUBAGENT_MAX_TURNS,
        permission_mode: str = DEFAULT_PERMISSION_MODE,
        output_mode: str = "auto",
        allowed_tools: Optional[List[str]] = None,
        disallowed_tools: Optional[List[str]] = None,
        extra_env: Optional[Dict[str, str]] = None,
        sandbox_image: Optional[str] = None,
        execution_backend: Optional[str] = None,
        execution_budget: Optional[str] = None,
        efficiency_mode: Optional[str] = None,
        scope_mode: Optional[str] = None,
    ) -> None:
        setup_logging()
        cfg_kwargs: Dict[str, Any] = {
            "model_name": model_name,
            "fallback_model": fallback_model,
            "base_savedir": base_savedir,
            "max_turns": max_turns,
            "subagent_max_turns": subagent_max_turns,
            "permission_mode": permission_mode,
            "output_mode": output_mode,
            "extra_env": dict(extra_env or {}),
        }
        if allowed_tools is not None:
            cfg_kwargs["allowed_tools"] = list(allowed_tools)
        if sandbox_image is not None:
            cfg_kwargs["sandbox_image"] = sandbox_image or None
        if execution_backend is not None:
            cfg_kwargs["execution_backend"] = execution_backend
        if execution_budget is not None:
            cfg_kwargs["execution_budget"] = execution_budget
        if efficiency_mode is not None:
            cfg_kwargs["efficiency_mode"] = efficiency_mode
        if scope_mode is not None:
            cfg_kwargs["scope_mode"] = scope_mode
        if disallowed_tools is not None:
            cfg_kwargs["disallowed_tools"] = list(disallowed_tools)
        self.config = RunConfig(**cfg_kwargs)

    def analyze_folder(
        self,
        data_folder: str,
        use_meta_goal: bool = True,
        output_mode: Optional[str] = None,
        include_background: bool = True,
        question: Optional[str] = None,
        progress_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> Dict[str, Any]:
        """Analyze one flag folder and return the documented dict schema."""

        cfg = RunConfig(**self.config.__dict__)
        if output_mode:
            cfg.output_mode = output_mode

        flag_name, meta = folder_signature(data_folder)
        if not use_meta_goal:
            meta = dict(meta or {})
            meta.pop("goal", None)
            meta.pop("question", None)

        question_text = (
            (question or "").strip()
            or str((meta or {}).get("goal") or (meta or {}).get("question") or "").strip()
        )
        if question_text:
            meta = dict(meta or {})
            meta["goal"] = question_text

        inputs = [it.to_dict() for it in list_inputs(data_folder)]
        resolved = str(resolve_flag_dir(data_folder))
        route_started = time.perf_counter()
        analysis_id = uuid.uuid4().hex[:12]
        route = plan_analysis(
            question_text, inputs, output_mode=cfg.output_mode
        ).with_attempt(analysis_id=analysis_id, attempt_id=1)
        route = apply_execution_budget(route, cfg.execution_budget)
        route_ms = int((time.perf_counter() - route_started) * 1000)
        logger.info(
            "analysis start: model=%s, execution=%s, delivery=%s, folder=%s, inputs=%d, types=%s",
            cfg.model_name, route.execution_mode, route.delivery_mode, resolved, len(inputs),
            [it.get("category", "?") for it in inputs],
        )
        started = time.time()
        earlier_artifacts: list[RunArtifacts] = []
        upgraded = False

        def _execute(current_route: AnalysisRoute) -> tuple[Dict[str, Any], RunArtifacts]:
            coroutine = run_orchestrator(
                resolved,
                question_text,
                meta if include_background else {},
                inputs,
                cfg,
                current_route,
                progress_callback,
            )
            try:
                return asyncio.run(coroutine)
            except RuntimeError as exc:
                if "asyncio.run() cannot be called" not in str(exc):
                    raise
                loop = asyncio.new_event_loop()
                try:
                    return loop.run_until_complete(coroutine)
                finally:
                    loop.close()

        def _emit_control(
            target: RunArtifacts,
            *,
            phase: str,
            status: str,
            title: str,
            detail: str,
            **extra: Any,
        ) -> None:
            seq = max(
                [
                    int(event.get("seq") or 0)
                    for event in target.events
                    if int(event.get("attempt_id") or 1) == target.attempt_id
                ]
                or [0]
            ) + 1
            event = {
                "type": "analysis_event",
                "analysis_id": analysis_id,
                "attempt_id": target.attempt_id,
                "parent_attempt_id": target.parent_attempt_id,
                "seq": seq,
                "phase": phase,
                "status": status,
                "title": title,
                "detail": detail,
                "elapsed_ms": int((time.time() - started) * 1000),
                "response_language": route.response_language,
                "message_key": f"analysis.{phase}.{status}",
                "visibility": "user",
                **extra,
            }
            target.events.append(event)
            if progress_callback is not None:
                try:
                    progress_callback(dict(event))
                except Exception:
                    pass

        while True:
            try:
                payload, artifacts = _execute(route)
                break
            except AnalysisRecoveryRequired as exc:
                failure_artifacts = exc.artifacts or RunArtifacts(
                    analysis_id=analysis_id,
                    attempt_id=route.attempt_id,
                    parent_attempt_id=route.parent_attempt_id,
                    response_language=route.response_language,
                    route=route.to_dict(),
                )
                if not upgraded and _should_upgrade(route, exc.kind):
                    next_route = upgrade_execution(route, inputs)
                    if next_route is not None:
                        next_route = apply_execution_budget(next_route, cfg.execution_budget)
                        _emit_control(
                            failure_artifacts,
                            phase="recover",
                            status="completed",
                            title=(
                                "已切换到更完整的分析方式继续处理"
                                if route.response_language == "zh-CN"
                                else "Continuing with a more complete analysis"
                            ),
                            detail=(
                                "问题和交付形式保持不变"
                                if route.response_language == "zh-CN"
                                else "The question and delivery format remain unchanged"
                            ),
                            recovered=True,
                            reason_code="controlled_execution_upgrade",
                            execution_mode=next_route.execution_mode,
                            delivery_mode=route.delivery_mode,
                        )
                        earlier_artifacts.append(failure_artifacts)
                        route = next_route.with_attempt(
                            analysis_id=analysis_id,
                            attempt_id=route.attempt_id + 1,
                            parent_attempt_id=route.attempt_id,
                            escalation_reason=exc.kind,
                        )
                        upgraded = True
                        continue
                payload = _needs_input_payload(
                    question_text,
                    route,
                    kind=exc.kind,
                    error=str(exc),
                    artifacts=failure_artifacts,
                    inputs=inputs,
                )
                artifacts = failure_artifacts
                request = payload["needs_input"]
                _emit_control(
                    artifacts,
                    phase="needs_input",
                    status="needs_input",
                    title=request["question"],
                    detail=request["reason"],
                    needs_input=request,
                    options=request["options"],
                    resume_token=request["resume_token"],
                )
                break
            except Exception as exc:  # provider/transport failures before a ResultMessage
                kind = "provider" if _looks_like_provider_error(str(exc)) else "execution"
                artifacts = RunArtifacts(
                    analysis_id=analysis_id,
                    attempt_id=route.attempt_id,
                    parent_attempt_id=route.parent_attempt_id,
                    response_language=route.response_language,
                    route=route.to_dict(),
                )
                payload = _needs_input_payload(
                    question_text,
                    route,
                    kind=kind,
                    error=str(exc),
                    artifacts=artifacts,
                    inputs=inputs,
                )
                request = payload["needs_input"]
                _emit_control(
                    artifacts,
                    phase="needs_input",
                    status="needs_input",
                    title=request["question"],
                    detail=request["reason"],
                    needs_input=request,
                    options=request["options"],
                    resume_token=request["resume_token"],
                )
                break

        artifacts = _merge_attempt_artifacts(earlier_artifacts, artifacts)
        _enrich_with_provenance(payload, artifacts, question_text, route)
        duration = time.time() - started
        artifacts.phase_timings["routing_ms"] = route_ms

        result: Dict[str, Any] = dict(payload)
        result["meta"] = meta or {}
        result["_meta"] = {
            "flag": flag_name,
            "model": cfg.model_name,
            "fallback_model": None,
            "output_mode": cfg.output_mode,
            "response_language": route.response_language,
            "execution_mode": route.execution_mode,
            "delivery_mode": route.delivery_mode,
            "permission_mode": cfg.permission_mode,
            "duration_seconds": round(duration, 3),
            "route": route.to_dict(),
            "inputs": inputs,
            "artifacts": _serialize_artifacts(artifacts),
        }

        savedir = cfg.savedir_for_flag(flag_name)
        _persist_evidence(savedir, artifacts)
        if not route.report_required or result.get("status") == "needs_input":
            # A rerun may reuse the same savedir. Do not expose a report from a
            # previous deep run as if it belonged to this direct answer.
            (savedir / "report.md").unlink(missing_ok=True)
        _persist(savedir, result, artifacts)

        # A report is a product choice, not the mandatory wrapper around every
        # answer.  Direct and focused routes persist their evidence JSON only.
        if route.report_required and result.get("status") != "needs_input":
            try:
                from .reports.report_builder import build_report

                logger.info("analysis generating report...")
                report_started = time.perf_counter()
                report_path = build_report(str(savedir))
                artifacts.phase_timings["report_ms"] = int(
                    (time.perf_counter() - report_started) * 1000
                )
                result["_meta"]["report_path"] = report_path
                result["_meta"]["report_generated"] = True
            except Exception as exc:  # pragma: no cover - rendering is non-critical
                result["_meta"]["report_generated"] = False
                logger.warning("report generation failed: %s", exc)
        else:
            result["_meta"]["report_generated"] = False

        final_duration = time.time() - started
        result["_meta"]["duration_seconds"] = round(final_duration, 3)
        result["_meta"]["artifacts"] = _serialize_artifacts(artifacts)
        _persist(savedir, result, artifacts)

        if progress_callback is not None and result.get("status") != "needs_input":
            current_attempt_seq = max(
                [
                    int(event.get("seq") or 0)
                    for event in artifacts.events
                    if int(event.get("attempt_id") or 1) == route.attempt_id
                ]
                or [0]
            )
            event = {
                "type": "analysis_event",
                "analysis_id": artifacts.analysis_id,
                "attempt_id": route.attempt_id,
                "parent_attempt_id": route.parent_attempt_id,
                "seq": current_attempt_seq + 1,
                "phase": "complete",
                "status": "completed",
                "title": (
                    "分析结果已交付"
                    if route.response_language == "zh-CN"
                    else "Analysis result delivered"
                ),
                "detail": (
                    ("已生成可下载报告" if route.report_required else "已直接返回分析答案")
                    if route.response_language == "zh-CN"
                    else ("A downloadable report was generated" if route.report_required else "The analysis answer was returned directly")
                ),
                "elapsed_ms": int(final_duration * 1000),
                "route": route.mode,
                "execution_mode": route.execution_mode,
                "delivery_mode": route.delivery_mode,
                "response_language": route.response_language,
                "message_key": "analysis.complete.completed",
                "visibility": "user",
                "report_generated": bool(result["_meta"].get("report_generated")),
            }
            artifacts.events.append(event)
            try:
                progress_callback(dict(event))
            except Exception:
                pass
            result["_meta"]["artifacts"] = _serialize_artifacts(artifacts)
            _persist(savedir, result, artifacts)

        logger.info(
            "analysis done: insights=%d, duration=%.1fs, parse_error=%s, savedir=%s",
            len(result.get("synthesized_insights") or []),
            final_duration,
            artifacts.parse_error,
            savedir,
        )
        return result


def main() -> None:  # pragma: no cover - manual smoke harness
    import argparse

    parser = argparse.ArgumentParser(description="dataflow_analysis smoke runner")
    parser.add_argument("folder", help="path to a flag folder or its output dir")
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--output-mode", default="auto")
    args = parser.parse_args()

    entry = InsightEntry(model_name=args.model, output_mode=args.output_mode)
    out = entry.analyze_folder(args.folder)
    print(json.dumps(out, ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":  # pragma: no cover
    main()
