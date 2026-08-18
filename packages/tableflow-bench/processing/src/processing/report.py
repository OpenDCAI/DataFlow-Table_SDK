from __future__ import annotations

import json
import math
from collections import Counter
from pathlib import Path
from typing import Any

from .runner import read_records


BACKENDS = ("our", "claude_code", "codex")
CATEGORIES = ("Debugging", "Financial_Model", "Template")


def build_report(
    *,
    run_root: str | Path,
    output_path: str | Path,
    model: str,
    input_rate: float | None = None,
    output_rate: float | None = None,
    cache_read_rate: float | None = None,
    cache_write_rate: float | None = None,
) -> str:
    root = Path(run_root).expanduser().resolve()
    backends = [backend for backend in BACKENDS if (root / backend).is_dir()]
    run_config = _run_config(root, backends)
    rows = [
        _backend_summary(root, backend, input_rate, output_rate, cache_read_rate, cache_write_rate)
        for backend in backends
    ]
    rate_note = _rate_note(input_rate, output_rate, cache_read_rate, cache_write_rate)
    lines = [
        "# Processing 模块 SpreadsheetBench 2 烟测报告",
        "",
        "## 1. 评测设置",
        "",
        f"本轮三个系统统一使用 `{model}`，通过本地 New API 入口运行。群文档指定模型为 Claude-sonnet-5；当前网关未提供该模型，因此本报告属于工程预评测。模型条件与正式要求有偏差，技术报告中的正式横向结论应在指定模型可用后复测。",
        "",
        f"评测对象为 Processing 单模块。本轮每套系统抽取 {run_config['task_count']} 个非可视任务，覆盖 Debugging、Financial_Model、Template，结果用于验证评测链路和观察典型行为，不外推为全量性能。SpreadsheetBench 2 全集共 321 个任务：Debugging 100、Financial_Model 100、Template 97、Visualization 24。",
        "",
        f"运行时只向 Agent 提供原始工作簿、任务文本和目标输出路径。Gold 工作簿、answer_position、可视化 rubric、官方评分脚本和数据集任务编号均留在运行目录之外。本轮并发数为 {run_config['workers']}，网络、限流和 provider 超时配置为最多尝试 {run_config['max_infra_attempts']} 次；为控制烟测耗时，本次在第 {run_config['observed_max_attempt']} 轮结束后停止后续补跑。模型正常返回但答案错误时不重新采样。",
        "",
        "## 2. 总体结果",
        "",
        "| 系统 | 有效工作簿 | Agent 失败 | 基础设施失败 | Exact | 原内容保持 | 目标修改 | P50(s) | P95(s) | 可计费 tokens | 估算费用(USD) |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for row in rows:
        lines.append(
            "| {backend} | {completed} | {agent_failure} | {infra_failure} | {accuracy} | {regression_accuracy} | {modification_accuracy} | {p50} | {p95} | {tokens} | {cost} |".format(
                **row
            )
        )
    lines.extend(["", "### 分类别准确率", "", "| 系统 | Debugging | Financial Model | Template |", "|---|---:|---:|---:|"])
    for row in rows:
        lines.append(
            f"| {row['backend']} | {row['Debugging']} | {row['Financial_Model']} | {row['Template']} |"
        )
    lines.extend(
        [
            "",
            "exact accuracy 只有在该任务的 regression cells 与 modification cells 全部通过时才记为 1。`runtime_accept` 不参与判分，生成的工作簿只要存在且可读取，就交给官方 Gold evaluator。",
            "",
            "## 3. 错误分布",
            "",
            "| 系统 | 缺少工作簿 | 修改目标错误 | 原内容回归 | 工作表缺失 | 其他 |",
            "|---|---:|---:|---:|---:|---:|",
        ]
    )
    for row in rows:
        errors = row["errors"]
        lines.append(
            f"| {row['backend']} | {errors['missing_output']} | {errors['modification']} | {errors['regression']} | {errors['missing_sheet']} | {errors['other']} |"
        )
    lines.extend(
        [
            "",
            "### 逐任务结果",
            "",
            "| 系统 | 任务 | 运行状态 | Exact | 原内容保持 | 目标修改 | 延迟(s) | 首个差异 |",
            "|---|---|---|---:|---:|---:|---:|---|",
        ]
    )
    for detail in _task_details(root, backends):
        lines.append(
            "| {backend} | {task} | {status} | {exact} | {regression} | {modification} | {latency} | {error} |".format(
                **detail
            )
        )
    lines.extend(
        [
            "",
            "错误分布按官方 evaluator 返回的首个错误归类，用于快速定位失败阶段；它不替代逐任务轨迹分析。每条任务的 stdout/stderr、SDK result、重试记录、token 使用和最终工作簿均保留在本地运行目录。",
            "",
            "## 4. 效率与 API 成本",
            "",
            "延迟按单任务端到端墙钟时间统计，P50/P95 取每个任务的最终记录。网络补跑产生的 tokens 和时长计入总消耗，避免只报告成功尝试。",
            "",
            "```text",
            "cost = (input_tokens * input_rate",
            "      + output_tokens * output_rate",
            "      + cache_read_tokens * cache_read_rate",
            "      + cache_write_tokens * cache_write_rate) / 1,000,000",
            "```",
            "",
            rate_note,
            "",
            "## 5. 公平性与可复现性",
            "",
            "- 三个系统使用同一模型、同一份任务文本、同一输入工作簿和同一输出要求。",
            "- 每个任务在独立目录运行，Agent 无法访问 Gold、answer_position、评分脚本或其他任务。",
            "- Our 关闭 script replay、public finalizer、Gold runtime repair 和任务 ID 分支。",
            "- 输出统一命名为官方要求的 `<id>_output.xlsx`。官方 evaluator 的 Git commit 与 SHA-256 写入评分 JSON。",
            "- API key 只从环境变量读取，不进入 manifest、轨迹、报告或 PR。",
            "- 评测代码位于 `packages/tableflow-bench/processing`；数据集、Gold、运行工作区和生成文件不进入 PR。",
            "",
            "## 6. 已知限制",
            "",
            "- 当前模型与群文档指定模型不同，本轮结果只能反映 120B 条件下的工程表现。",
            "- 上游接口的 Responses 与 Anthropic Messages 流式返回不可用；CLI 基线通过本地 StreamBridge 将同一非流式响应转换成标准 SSE 事件，桥接层不修改提示词、工具调用或模型输出。",
            "- Visualization 的 24 个任务需要具备图像输入能力的官方 checklist 评分模型，目前保持未评分。",
            "- 公式缓存值在评分前由桌面 Excel 执行 CalculateFullRebuild；刷新失败会记录在评分 JSON 中。",
            "",
            "## 7. 交付物",
            "",
            "- 统一评测 CLI、三套 adapter、断点续跑与基础设施重试。",
            "- 官方非可视 scorer 封装、Excel 公式刷新、核心代码风险扫描。",
            "- 运行 manifest、逐任务 JSONL、完整轨迹、评分 JSON 和本报告。",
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
    input_rate: float | None,
    output_rate: float | None,
    cache_read_rate: float | None,
    cache_write_rate: float | None,
) -> dict[str, Any]:
    records = read_records(root / backend / "results.jsonl")
    latest: dict[str, dict[str, Any]] = {}
    for row in records:
        latest[str(row.get("task_uid"))] = row
    statuses = Counter(str(row.get("status")) for row in latest.values())
    latencies = sorted(float(row.get("latency_sec") or 0) for row in latest.values())
    usage = [row.get("usage") if isinstance(row.get("usage"), dict) else {} for row in records]
    input_tokens = sum(int(item.get("input_tokens") or 0) for item in usage)
    output_tokens = sum(int(item.get("output_tokens") or 0) for item in usage)
    cache_read = sum(int(item.get("cache_read_tokens") or 0) for item in usage)
    cache_write = sum(int(item.get("cache_write_tokens") or 0) for item in usage)
    score = _read_score(root, backend)
    overall = score.get("overall_non_visual") if isinstance(score.get("overall_non_visual"), dict) else {}
    categories = score.get("categories") if isinstance(score.get("categories"), dict) else {}
    rates = (input_rate, output_rate, cache_read_rate, cache_write_rate)
    billable_tokens = input_tokens + output_tokens + cache_read + cache_write
    if any(value is None for value in rates) or billable_tokens == 0:
        cost = "N/A"
    else:
        amount = (
            input_tokens * float(input_rate)
            + output_tokens * float(output_rate)
            + cache_read * float(cache_read_rate)
            + cache_write * float(cache_write_rate)
        ) / 1_000_000
        cost = f"{amount:.4f}"
    return {
        "backend": backend,
        "completed": str(statuses["completed"]),
        "agent_failure": str(statuses["agent_failure"]),
        "infra_failure": str(statuses["infra_failure"]),
        "accuracy": _format_accuracy(overall),
        "regression_accuracy": _format_ratio(overall.get("regression_accuracy")),
        "modification_accuracy": _format_ratio(overall.get("modification_accuracy")),
        "p50": f"{_percentile(latencies, 0.50):.1f}" if latencies else "N/A",
        "p95": f"{_percentile(latencies, 0.95):.1f}" if latencies else "N/A",
        "tokens": str(billable_tokens) if billable_tokens else "N/A",
        "cost": cost,
        "errors": _error_taxonomy(score.get("scores")),
        **{
            category: _format_accuracy(categories.get(category) if isinstance(categories.get(category), dict) else {})
            for category in CATEGORIES
        },
    }


def _read_score(root: Path, backend: str) -> dict[str, Any]:
    path = root / backend / "scores" / "official_non_visual.json"
    if not path.is_file():
        return {}
    value = json.loads(path.read_text(encoding="utf-8"))
    return value if isinstance(value, dict) else {}


def _task_details(root: Path, backends: list[str]) -> list[dict[str, str]]:
    details: list[dict[str, str]] = []
    for backend in backends:
        records = read_records(root / backend / "results.jsonl")
        latest = {str(row.get("task_uid")): row for row in records}
        scores = _read_score(root, backend).get("scores")
        if not isinstance(scores, list):
            continue
        for score in scores:
            if not isinstance(score, dict):
                continue
            task = f"{score.get('category')}/{score.get('id')}"
            record = latest.get(task, {})
            details.append(
                {
                    "backend": backend,
                    "task": task,
                    "status": str(record.get("status") or "missing"),
                    "exact": _format_ratio(score.get("accuracy")),
                    "regression": _format_ratio(score.get("regression_accuracy")),
                    "modification": _format_ratio(score.get("modification_accuracy")),
                    "latency": f"{float(record.get('latency_sec') or 0):.1f}" if record else "N/A",
                    "error": _markdown_cell(str(score.get("error_message") or "")),
                }
            )
    return details


def _markdown_cell(text: str, limit: int = 110) -> str:
    compact = " ".join(text.split()).replace("|", "\\|")
    return compact if len(compact) <= limit else compact[: limit - 3] + "..."


def _run_config(root: Path, backends: list[str]) -> dict[str, int]:
    manifests: list[dict[str, Any]] = []
    for backend in backends:
        path = root / backend / "run_manifest.json"
        if path.is_file():
            value = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(value, dict):
                manifests.append(value)
    return {
        "task_count": max((int(item.get("task_count") or 0) for item in manifests), default=0),
        "workers": max((int(item.get("workers") or 0) for item in manifests), default=0),
        "max_infra_attempts": max(
            (int(item.get("max_infra_attempts") or 0) for item in manifests), default=0
        ),
        "observed_max_attempt": max(
            (
                int(row.get("attempt") or 0)
                for backend in backends
                for row in read_records(root / backend / "results.jsonl")
            ),
            default=0,
        ),
    }


def _format_accuracy(summary: dict[str, Any]) -> str:
    if "accuracy" not in summary:
        return "N/A"
    correct = int(summary.get("correct_tasks") or 0)
    total = int(summary.get("task_count") or 0)
    return f"{100 * float(summary['accuracy']):.2f}% ({correct}/{total})"


def _format_ratio(value: Any) -> str:
    return "N/A" if value is None else f"{100 * float(value):.2f}%"


def _rate_note(
    input_rate: float | None,
    output_rate: float | None,
    cache_read_rate: float | None,
    cache_write_rate: float | None,
) -> str:
    rates = (input_rate, output_rate, cache_read_rate, cache_write_rate)
    if any(value is None for value in rates):
        return "未提供网关实际结算单价时，报告保留 token 实测值并将费用标为 N/A。单价参数由命令行显式传入，不使用其他厂商公开价格代替当前 New API 的内部结算价。"
    return (
        "本轮按本地 New API 的结算配置计算："
        f"input ${input_rate:g}/M、output ${output_rate:g}/M、"
        f"cache read ${cache_read_rate:g}/M、cache write ${cache_write_rate:g}/M。"
    )


def _error_taxonomy(scores: Any) -> Counter[str]:
    counts: Counter[str] = Counter()
    if not isinstance(scores, list):
        return counts
    for row in scores:
        if not isinstance(row, dict) or float(row.get("accuracy") or 0) == 1.0:
            continue
        error = str(row.get("error_message") or "").lower()
        if "output file not exist" in error:
            counts["missing_output"] += 1
        elif "worksheet not found" in error:
            counts["missing_sheet"] += 1
        elif "modification error" in error:
            counts["modification"] += 1
        elif "regression error" in error:
            counts["regression"] += 1
        else:
            counts["other"] += 1
    return counts


def _percentile(values: list[float], fraction: float) -> float:
    if not values:
        return math.nan
    index = (len(values) - 1) * fraction
    lower = math.floor(index)
    upper = math.ceil(index)
    if lower == upper:
        return values[lower]
    return values[lower] + (values[upper] - values[lower]) * (index - lower)
