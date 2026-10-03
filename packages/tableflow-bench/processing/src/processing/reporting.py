from __future__ import annotations

import json
import math
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .contracts import BACKENDS, NON_VISUAL_CATEGORIES
from .runner import read_records


def build_report(
    *,
    run_root: str | Path,
    output_path: str | Path,
    input_rate: float | None = None,
    output_rate: float | None = None,
    cache_read_rate: float | None = None,
    cache_write_rate: float | None = None,
) -> str:
    root = Path(run_root).expanduser().resolve()
    backends = [backend for backend in BACKENDS if (root / backend / "manifest.json").is_file()]
    if not backends:
        raise FileNotFoundError(f"No backend manifests found under {root}")
    manifests = {
        backend: _read_json(root / backend / "manifest.json") for backend in backends
    }
    comparable_fields = (
        "model",
        "base_url",
        "context_window",
        "model_call_limit",
        "workers",
        "timeout_sec",
        "max_infra_attempts",
        "prompt_contract",
        "prompt_transport",
        "prompt_source_sha256",
        "prompt_set_digest",
        "official_tool_sha256",
        "task_uids",
        "dataset_public_digest",
    )
    baseline = manifests[backends[0]]
    inconsistent = [
        field
        for field in comparable_fields
        if any(manifest.get(field) != baseline.get(field) for manifest in manifests.values())
    ]
    if inconsistent:
        raise ValueError(
            "Backends are not directly comparable; manifest fields differ: "
            + ", ".join(inconsistent)
        )
    models = {str(item.get("model")) for item in manifests.values()}
    contracts = {str(item.get("prompt_contract")) for item in manifests.values()}
    task_counts = {int(item.get("task_count") or 0) for item in manifests.values()}
    if len(models) != 1 or len(contracts) != 1 or len(task_counts) != 1:
        raise ValueError("Backends do not share one model, prompt contract, and task count")

    summaries = [
        _backend_summary(
            root,
            backend,
            input_rate=input_rate,
            output_rate=output_rate,
            cache_read_rate=cache_read_rate,
            cache_write_rate=cache_write_rate,
        )
        for backend in backends
    ]
    model = next(iter(models))
    prompt_contract = next(iter(contracts))
    prompt_transport = str(baseline.get("prompt_transport") or "N/A")
    prompt_set_digest = str(baseline.get("prompt_set_digest") or "N/A")
    prompt_source_sha256 = baseline.get("prompt_source_sha256") or {}
    model_call_limit = int(baseline["model_call_limit"])
    task_count = next(iter(task_counts))
    lines = [
        "# Processing 模块 SpreadsheetBench 2 评测报告",
        "",
        "## 评测口径",
        "",
        f"- 模型：`{model}`",
        f"- 官方 CLI prompt 契约：`{prompt_contract}`",
        f"- 提示词传输编码/换行：`{prompt_transport}`",
        f"- 全部渲染后提示词摘要：`{prompt_set_digest}`",
        f"- 官方 prompt 源文件 SHA-256：`{json.dumps(prompt_source_sha256, ensure_ascii=False, sort_keys=True)}`",
        f"- 每个系统选中任务数：{task_count}",
        f"- 每题模型调用上限：{model_call_limit}",
        "- Claude Code 与 Codex 接收官方 CLI instance prompt；Our 在 Processing 模块边界接收其中完全相同的公开业务 instruction。",
        "- 各系统的原生 system prompt 与工具集属于被测能力，不强行改写为同一套 scaffold。",
        "- Agent 运行目录只预置输入工作簿；Gold、answer_position 和评分器不进入任务目录。",
        "- 非可视完整类别直接运行未修改的官方 evaluator；公式值评分前仅对非可视输出使用桌面 Excel 刷新缓存。",
        "- Visualization 使用官方脚本和论文指定的 GLM-4.6V checklist judge；未配置该独立 judge 时不伪造分数。",
        "",
        "## 总体结果",
        "",
        "| 系统 | 成功产物 | Agent失败 | 基础设施失败 | Accuracy（非可视） | Modification | Visualization Acc | Overall Acc | 原内容保持（诊断） | P50(s) | P95(s) | 总tokens | API cost(USD) |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for summary in summaries:
        lines.append(
            "| {backend} | {completed} | {agent_failure} | {infra_failure} | "
            "{accuracy} | {modification} | {visualization} | {overall_accuracy} | "
            "{regression} | {p50} | {p95} | {tokens} | {cost} |".format(**summary)
        )

    lines.extend(
        [
            "",
            "## 统一适配器计时分解",
            "",
            "| 系统 | Provider wait 墙钟均值(s) | Adapter 非请求残差均值(s) | Excel 排队均值(s) | 完整计时覆盖率 |",
            "|---|---:|---:|---:|---:|",
        ]
    )
    for summary in summaries:
        lines.append(
            f"| {summary['backend']} | {summary['provider_wait_mean']} | "
            f"{summary['adapter_non_request_mean']} | {summary['excel_queue_mean']} | "
            f"{summary['timing_coverage']} |"
        )

    lines.extend(
        [
            "",
            "## 分类别准确率",
            "",
            "| 系统 | Debugging Acc / Modif. | Financial Model Acc / Modif. | Template Acc / Modif. | Visualization rubric |",
            "|---|---:|---:|---:|---:|",
        ]
    )
    for summary in summaries:
        lines.append(
            f"| {summary['backend']} | {summary['Debugging']} | "
            f"{summary['Financial_Model']} | {summary['Template']} | "
            f"{summary['Visualization']} |"
        )

    lines.extend(
        [
            "",
            "## 指标计算方式",
            "",
            "- Accuracy：论文的任务级指标。非可视任务只有目标单元格和应保持不变的单元格全部匹配 Gold 才记 1。",
            "- Modification：论文的单元格级指标。先计算每题目标修改单元格命中率，再对所有适用题取平均；缺失输出按 0 计。",
            "- Visualization Acc：GLM-4.6V 对每题专家 checklist 的通过比例，再跨题平均。官方脚本另给出的 `score > 0.7` 二值任务通过率只作补充。",
            "- Overall Acc：按题数加权合并 297 道非可视任务的二值 Accuracy 与 24 道可视任务的 checklist 通过比例。",
            "- 原内容保持：官方 regression_accuracy 的诊断性任务均值，不是论文主表中的主指标。",
            "- 官方公开代码会从 Modification 聚合中排除缺失产物；该原始值保留在评分 JSON，报告主表按论文定义将缺失产物计 0。",
            "- P50/P95：每个任务最终一次尝试的端到端墙钟耗时分位数。",
            "- 统一适配器计时：Provider wait 使用已完成请求时间区间的并集；Adapter 非请求残差是适配器墙钟减该并集，包含本地 IPC、退避和 Excel 等非请求时间。只有完整遥测任务进入均值，覆盖率单独报告。",
            "- 总 tokens 与成本：包含基础设施重试的所有尝试，不只统计成功任务。",
            "",
            "```text",
            "estimated_cost = (input_tokens * input_rate",
            "                + output_tokens * output_rate",
            "                + cache_read_tokens * cache_read_rate",
            "                + cache_write_tokens * cache_write_rate) / 1_000_000",
            "```",
            "",
            _rate_note(input_rate, output_rate, cache_read_rate, cache_write_rate),
            "",
            "## 可复现信息",
            "",
            f"- 运行目录：`{root}`",
            f"- 生成时间：{datetime.now(timezone.utc).isoformat()}",
            "- 每个 backend 的 manifest、records.jsonl、逐尝试日志、输出工作簿和官方评分 JSON 均保留在运行目录。",
            "- 官方 evaluator 文件哈希、原始 JSON、可视 judge 信息以及逐题分数均保留，便于复核。",
            "",
        ]
    )
    text = "\n".join(lines)
    output = Path(output_path)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(text, encoding="utf-8", newline="\n")
    return text


def _backend_summary(
    root: Path,
    backend: str,
    *,
    input_rate: float | None,
    output_rate: float | None,
    cache_read_rate: float | None,
    cache_write_rate: float | None,
) -> dict[str, str]:
    records = read_records(root / backend / "records.jsonl")
    latest: dict[str, dict[str, Any]] = {}
    for row in records:
        latest[str(row.get("task_uid") or "")] = row
    statuses = Counter(str(row.get("status") or "") for row in latest.values())
    durations = sorted(float(row.get("duration_sec") or 0) for row in latest.values())
    timing_rows = []
    for row in latest.values():
        metadata = row.get("metadata")
        timing = metadata.get("timing") if isinstance(metadata, dict) else None
        if (
            isinstance(timing, dict)
            and timing.get("provider_timing_complete") is True
            and timing.get("provider_window_known") is True
            and timing.get("adapter_non_request_seconds") is not None
        ):
            timing_rows.append(timing)

    def _timing_mean(name: str) -> str:
        values = [
            float(item[name])
            for item in timing_rows
            if item.get(name) is not None
        ]
        return f"{sum(values) / len(values):.3f}" if values else "N/A"

    usages = [row.get("usage") if isinstance(row.get("usage"), dict) else {} for row in records]
    input_tokens = sum(int(item.get("input_tokens") or 0) for item in usages)
    output_tokens = sum(int(item.get("output_tokens") or 0) for item in usages)
    cache_read = sum(int(item.get("cache_read_tokens") or 0) for item in usages)
    cache_write = sum(int(item.get("cache_write_tokens") or 0) for item in usages)
    reported_costs = [
        float(item["reported_cost_usd"])
        for item in usages
        if item.get("reported_cost_usd") is not None
    ]
    rates = (input_rate, output_rate, cache_read_rate, cache_write_rate)
    all_attempts_report_cost = bool(usages) and all(
        item.get("reported_cost_usd") is not None for item in usages
    )
    if all(rate is not None for rate in rates):
        estimated = (
            input_tokens * float(input_rate)
            + output_tokens * float(output_rate)
            + cache_read * float(cache_read_rate)
            + cache_write * float(cache_write_rate)
        ) / 1_000_000
        cost = f"{estimated:.6f}"
    elif all_attempts_report_cost:
        cost = f"{sum(reported_costs):.6f}"
    else:
        cost = "N/A"
    score = _read_json(root / backend / "scores" / "official_non_visual.json")
    overall = score.get("overall_non_visual") if isinstance(score, dict) else {}
    categories = score.get("categories") if isinstance(score, dict) else {}
    visualization = score.get("visualization") if isinstance(score, dict) else {}
    visual_summary = (
        visualization.get("summary") if isinstance(visualization, dict) else {}
    )
    visual_metric = _format_metric(visual_summary, "all_task_avg_score")
    visual_selected = (
        int(visualization.get("selected_tasks") or 0)
        if isinstance(visualization, dict)
        else 0
    )
    total_tokens = input_tokens + output_tokens + cache_read + cache_write
    return {
        "backend": backend,
        "completed": str(statuses["completed"]),
        "agent_failure": str(statuses["agent_failure"]),
        "infra_failure": str(statuses["infra_failure"]),
        "accuracy": _format_metric(overall, "accuracy", include_count=True),
        "regression": _format_metric(overall, "regression_accuracy"),
        "modification": _format_metric(overall, "modification"),
        "visualization": visual_metric if visual_selected else "N/A (0 tasks)",
        "overall_accuracy": _overall_accuracy(overall, visual_summary, visual_selected),
        "p50": f"{_percentile(durations, 0.50):.1f}" if durations else "N/A",
        "p95": f"{_percentile(durations, 0.95):.1f}" if durations else "N/A",
        "provider_wait_mean": _timing_mean("provider_wait_wall_seconds"),
        "adapter_non_request_mean": _timing_mean("adapter_non_request_seconds"),
        "excel_queue_mean": _timing_mean("excel_queue_seconds"),
        "timing_coverage": f"{len(timing_rows)}/{len(latest)}" if latest else "0/0",
        "tokens": str(total_tokens) if total_tokens else "N/A",
        "cost": cost,
        **{
            category: _format_category(
                categories.get(category, {}) if isinstance(categories, dict) else {}
            )
            for category in NON_VISUAL_CATEGORIES
        },
        "Visualization": visual_metric if visual_selected else "N/A (0 tasks)",
    }


def _format_category(summary: dict[str, Any]) -> str:
    if not isinstance(summary, dict) or "accuracy" not in summary:
        return "N/A"
    return (
        f"{_format_metric(summary, 'accuracy', include_count=True)} / "
        f"{_format_metric(summary, 'modification')}"
    )


def _overall_accuracy(
    non_visual: dict[str, Any],
    visual: dict[str, Any],
    visual_selected: int,
) -> str:
    non_visual_count = int(non_visual.get("task_count") or 0)
    if non_visual_count == 0 and visual_selected == 0:
        return "N/A"
    if visual_selected == 0:
        return _format_metric(non_visual, "accuracy")
    if not isinstance(visual, dict) or "all_task_avg_score" not in visual:
        return "N/A"
    denominator = non_visual_count + visual_selected
    score = (
        float(non_visual.get("accuracy") or 0) * non_visual_count
        + float(visual.get("all_task_avg_score") or 0) * visual_selected
    ) / denominator
    return f"{100 * score:.2f}%"


def _format_metric(
    summary: dict[str, Any],
    key: str,
    *,
    include_count: bool = False,
) -> str:
    if not isinstance(summary, dict) or key not in summary:
        return "N/A"
    text = f"{100 * float(summary[key]):.2f}%"
    if include_count:
        text += f" ({int(summary.get('correct_tasks') or 0)}/{int(summary.get('task_count') or 0)})"
    return text


def _percentile(values: list[float], fraction: float) -> float:
    position = (len(values) - 1) * fraction
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return values[lower]
    return values[lower] + (values[upper] - values[lower]) * (position - lower)


def _rate_note(*rates: float | None) -> str:
    if any(rate is None for rate in rates):
        return "未提供统一结算单价且后端未返回费用时，API cost 显示为 N/A；不会套用其他厂商公开价格。"
    input_rate, output_rate, cache_read_rate, cache_write_rate = rates
    return (
        "API cost 使用命令行传入的同一组单价计算："
        f"input=${float(input_rate):g}/M，output=${float(output_rate):g}/M，"
        f"cache-read=${float(cache_read_rate):g}/M，"
        f"cache-write=${float(cache_write_rate):g}/M。"
    )


def _read_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    value = json.loads(path.read_text(encoding="utf-8"))
    return value if isinstance(value, dict) else {}
