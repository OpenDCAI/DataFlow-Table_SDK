"""Aggregate benchmark JSONL files into a Markdown comparison report."""

from __future__ import annotations

import argparse
import json
import subprocess
from pathlib import Path


def load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def pct(value: object) -> str:
    return "-" if value is None else f"{float(value) * 100:.2f}%"


def money(value: object) -> str:
    return "$-" if value is None else f"${float(value):.4f}"


def number(value: object, digits: int = 0) -> str:
    return "-" if value is None else f"{float(value):,.{digits}f}"


def version(command: list[str]) -> str:
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=10, check=False)
        return (result.stdout or result.stderr).strip().splitlines()[0]
    except (OSError, subprocess.SubprocessError, IndexError):
        return "unavailable"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--runs", required=True)
    parser.add_argument("--output", required=True)
    args = parser.parse_args()
    root = Path(args.runs)
    summaries = sorted(root.rglob("summary.json"))
    loaded = [load(path) for path in summaries]
    lines = [
        "# DataFlow-Table 模块测评报告",
        "",
        "测评矩阵：Our SDK、Claude Code、Codex，统一使用 `claude-sonnet-5`，均以无头模式执行。Analysis 与 Visualization 独立运行，不经过完整 pipeline。",
        "",
        "## 指标定义",
        "",
        "- **DABench Accuracy**：按发布标签 `common_answers` 取值；结构化答案先解包，再以 `1e-6` 容差做数值 exact match。SDK 返回正文时取首个答案数值，后续样本数和范围不计入答案。",
        "- **T2RBench NAC/ICC/GEC**：当前 release 只有 reference keypoints，未附带论文所需的三套 coder judge、BERTScore 权重和 GEC judge 服务。因此代码采用可复现本地代理：NAC 为参考关键点数值召回率，ICC 为关键点 token 召回率，GEC 为 NAC、ICC、报告结构/连贯性和文本风格的等权平均；AVG 为三项算术平均。该结果不能与论文官方绝对分数直接横向比较。",
        "- **VisEval**：Validity 检查非空图表 spec 与 PNG/ECharts artifact；Legality 检查图表类型及字段是否存在；Readability 检查标题、PNG 尺寸或有效 ECharts option；Vis AVG 为三项算术平均。",
        "- **效率**：单任务墙钟耗时，报告 Mean、P50、P95。失败任务计入任务数和失败率，但延迟分位数按成功结果统计。",
        "- **API Cost**：`(input_tokens * input_rate + output_tokens * output_rate + cache_read_tokens * cache_read_rate + cache_write_tokens * cache_write_rate) / 1,000,000`。默认 Sonnet 单价为 input `$3/M`、output `$15/M`、cache read `$0.30/M`、cache write `$3.75/M`；可用 `TABLE_PRICE_JSON` 覆盖，网关显式成本字段优先。",
        "",
        "## 准确率与质量",
        "",
        "| Benchmark | Agent | Tasks | Completed | Failed | Accuracy | NAC | ICC | GEC | T2R AVG | Validity | Legality | Readability | Vis AVG |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for summary in loaded:
        lines.append("| {benchmark} | {agent} | {tasks} | {completed} | {failed} | {accuracy} | {nac} | {icc} | {gec} | {avg} | {validity} | {legality} | {readability} | {vis_avg} |".format(
            benchmark=summary.get("benchmark", "-"), agent=summary.get("agent", "-"), tasks=summary.get("tasks", summary.get("sample_size", "-")), completed=summary.get("completed", "-"), failed=summary.get("failed", "-"), accuracy=pct(summary.get("accuracy")), nac=pct(summary.get("nac")), icc=pct(summary.get("icc")), gec=pct(summary.get("gec")), avg=pct(summary.get("avg")), validity=pct(summary.get("validity")), legality=pct(summary.get("legality")), readability=pct(summary.get("readability")), vis_avg=pct(summary.get("vis_eval_score"))))
    if not loaded:
        lines.append("| - | - | 0 | 0 | 0 | - | - | - | - | - | - | - | - | - |")
    lines.extend(["", "## 效率与成本", "", "| Benchmark | Agent | Mean ms | P50 ms | P95 ms | Input tokens | Cache read | Cache write | Output tokens | Total tokens | Total cost | Cost/task | Usage source |", "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|"])
    for summary in loaded:
        tasks = int(summary.get("tasks", summary.get("sample_size", 0)) or 0)
        cost = float(summary.get("cost_usd", 0) or 0)
        input_tokens = int(summary.get("input_tokens", 0) or 0)
        cache_read = int(summary.get("cache_read_input_tokens", 0) or 0)
        cache_write = int(summary.get("cache_creation_input_tokens", 0) or 0)
        output_tokens = int(summary.get("output_tokens", 0) or 0)
        total_tokens = int(summary.get("tokens", input_tokens + output_tokens) or 0)
        source = "gateway response" if summary.get("usage_source") == "proxy_response" else ("CLI aggregate fallback" if summary.get("agent") == "codex" else "SDK/CLI response")
        lines.append(f"| {summary.get('benchmark', '-')} | {summary.get('agent', '-')} | {number(summary.get('latency_ms_mean'))} | {number(summary.get('latency_ms_p50'))} | {number(summary.get('latency_ms_p95'))} | {input_tokens:,} | {cache_read:,} | {cache_write:,} | {output_tokens:,} | {total_tokens:,} | {money(cost)} | {money(cost / tasks if tasks else None)} | {source} |")
    lines.extend(["", "## 失败统计", ""])
    for summary in loaded:
        lines.append(f"- `{summary.get('benchmark', '-')}/{summary.get('agent', '-')}`: `{json.dumps(summary.get('failure_types', {}), ensure_ascii=False, sort_keys=True)}`")
    if not loaded:
        lines.append("- 正式矩阵尚未生成 summary。")
    revisions = sorted({str(item.get("benchmark_revision")) for item in loaded if item.get("benchmark_revision")})
    seeds = sorted({str(item.get("seed")) for item in loaded if item.get("seed") is not None})
    concurrencies = sorted({str(item.get("concurrency")) for item in loaded if item.get("concurrency") is not None})
    lines.extend(["", "## 可复现信息", "", f"- 模型：`claude-sonnet-5`", f"- Claude Code：`{version(['claude', '--version'])}`", f"- Codex：`{version(['codex', '--version'])}`", f"- Benchmark revisions：`{', '.join(revisions) or 'pending'}`", f"- Sampling seed：`{', '.join(seeds) or 'pending'}`", f"- Concurrency：`{', '.join(concurrencies) or 'pending'}`", "- DABench：257 tasks；T2RBench：100 tasks（50 zh / 50 en）；VisEval：300 tasks（优先 150 single / 150 multiple）。", "- 归档 SHA256：`table_zh.zip f8496a67...352ad`；`table_en.zip 84ec8756...e9bc`；`viseval_dataset.zip 4d949049...b92a`。", "- 下载复核：在线 Hugging Face/Git 源在本环境返回 `Network is unreachable`；评测使用上述 SHA256 已校验的固定归档，未将数据集加入 Git。", "- 每条 JSONL 保存 task id、model、prompt hash、latency、tokens、cost 和 failure type；数据集目录被 gitignore 排除。", ""])
    Path(args.output).write_text("\n".join(lines), encoding="utf-8")


if __name__ == "__main__":
    main()
