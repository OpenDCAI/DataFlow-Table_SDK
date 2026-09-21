"""Aggregate three-trial module summaries into a Feishu-ready Markdown report."""

from __future__ import annotations

import argparse
import json
import subprocess
from pathlib import Path
from typing import Any


def load(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def pct(value: object) -> str:
    return "-" if value is None else f"{float(value) * 100:.2f}%"


def money(value: object) -> str:
    return "$-" if value is None else f"${float(value):.4f}"


def number(value: object, digits: int = 0) -> str:
    return "-" if value is None else f"{float(value):,.{digits}f}"


def spread(summary: dict[str, Any], metric: str, formatter) -> str:
    mean = summary.get(f"{metric}_trial_mean", summary.get(metric))
    delta = summary.get(f"{metric}_trial_range")
    if mean is None:
        return "-"
    return f"{formatter(mean)} / {formatter(delta or 0)}"


def version(command: list[str]) -> str:
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=10, check=False)
        return (result.stdout or result.stderr).strip().splitlines()[0]
    except (OSError, subprocess.SubprocessError, IndexError):
        return "unavailable"


def summary_paths(root: Path) -> list[Path]:
    """Find only matrix summaries, without traversing per-task artifacts."""
    paths = list(root.glob("analysis/*/*/*/summary.json"))
    paths.extend(root.glob("visualization/*/*/*/summary.json"))
    return sorted(paths)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", required=True)
    parser.add_argument("--output", required=True)
    args = parser.parse_args()
    root = Path(args.runs)
    loaded = [load(path) for path in summary_paths(root)]
    loaded.sort(key=lambda item: (str(item.get("benchmark")), str(item.get("model")), str(item.get("agent"))))
    manifest_path = root / "matrix_manifest.json"
    manifest = load(manifest_path) if manifest_path.is_file() else {}
    analysis_versions = sorted({
        str(item.get("scoring_version") or "legacy-v1")
        for item in loaded if item.get("benchmark") in {"dabench", "t2rbench"}
    })

    lines = [
        "# DataFlow-Table Analysis / Visualization 模块测评报告",
        "",
        "本报告比较 Our SDK、Claude Code、Codex。三者均只调用目标模块，不运行完整 pipeline；生成模型统一为 `claude-sonnet-5`、`gpt-5.6-terra`、`deepseek-v4-flash`，全部采用无头模式。每个任务保留 3 次有效实验，API 调用失败不计入三次并按协议重试。下表中的 `均值 / 极差` 表示三轮整套实验的均值，以及最高分减最低分。",
        "",
        "## 指标定义",
        "",
        f"- **Analysis 评分版本**：`{', '.join(analysis_versions)}`。v2 按答案字段名匹配，支持单字段裸值；歧义标签单独列为不可评分。不同版本的分数不直接比较，v2 不宣称等同于官方 reformatter。",
        "- **DABench Accuracy**：按 release 的 `common_answers` 评分；结构化答案先解包，数值使用 `1e-6` 绝对/相对容差进行 exact match。",
        "- **T2RBench NAC / ICC / GEC / AVG**：release 未附论文外部 coder、BERTScore 权重和 GEC judge 服务，因此采用代码中可复现的本地代理指标：数值证据召回、关键点 token 召回、报告覆盖/结构/连贯/风格代理及三者算术平均。不可与论文官方绝对分数直接比较。",
        "- **VisEval**：Validity、Legality、Readability 检查图表产物合同；Semantic 检查图表类型和 X/Y 编码与 release 标注的一致性。失败结果按 0 分进入分母。",
        "- **PLOTCRAFT**：执行生成代码并保存图片，再用固定 `claude-sonnet-5` 视觉裁判和官方 rubric 评分。Task compliance 为 4 个二元项均值，Chart quality 为 5 个 0-2 分项均值，综合分为总得分除以 14。",
        "- **效率**：单任务 wall-clock 毫秒；报告每轮平均延迟与 P95 的三轮均值/极差。",
        "- **API Cost**：`(input*input_rate + output*output_rate + cache_read*cache_read_rate + cache_write*cache_write_rate) / 1,000,000`。统一费率卡：Sonnet `$3/$15/$0.30/$3.75`，Terra `$2/$12/$0.20/$2.50`，DeepSeek `$5/$25/$0.50/$6.25`（顺序为 input/output/cache-read/cache-write）；`TABLE_PRICE_JSON` 可覆盖。网关显式成本另存为诊断字段，不覆盖统一费率卡成本。PLOTCRAFT 总成本包含生成与视觉裁判。",
        "",
        "## Analysis 准确率",
        "",
        "| Benchmark | Model | Agent | Tasks x Trials | Accuracy 均值 / 极差 | NAC 均值 / 极差 | ICC 均值 / 极差 | GEC 均值 / 极差 | AVG 均值 / 极差 |",
        "|---|---|---|---:|---:|---:|---:|---:|---:|",
    ]
    for item in loaded:
        if item.get("benchmark") not in {"dabench", "t2rbench"}:
            continue
        lines.append(
            f"| {item.get('benchmark')} | {item.get('model')} | {item.get('agent')} | "
            f"{item.get('sample_size', 0)} x {item.get('trials', 0)} | {spread(item, 'accuracy', pct)} | "
            f"{spread(item, 'nac', pct)} | {spread(item, 'icc', pct)} | {spread(item, 'gec', pct)} | {spread(item, 'avg', pct)} |"
        )

    lines.extend([
        "",
        "## Visualization 准确率与质量",
        "",
        "| Benchmark | Model | Agent | Tasks x Trials | Validity / 极差 | Legality / 极差 | Readability / 极差 | Semantic / 极差 | Task compliance / 极差 | Chart quality / 极差 | Overall / 极差 |",
        "|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ])
    for item in loaded:
        if item.get("benchmark") not in {"viseval", "plotcraft"}:
            continue
        overall = "vis_eval_score" if item.get("benchmark") == "viseval" else "plotcraft_score"
        lines.append(
            f"| {item.get('benchmark')} | {item.get('model')} | {item.get('agent')} | "
            f"{item.get('sample_size', 0)} x {item.get('trials', 0)} | {spread(item, 'validity', pct)} | "
            f"{spread(item, 'legality', pct)} | {spread(item, 'readability', pct)} | {spread(item, 'semantic_score', pct)} | "
            f"{spread(item, 'task_compliance_pass_rate', pct)} | {spread(item, 'chart_quality_avg_score', lambda value: number(value, 3))} | "
            f"{spread(item, overall, pct)} |"
        )

    lines.extend([
        "",
        "## 效率与 API Cost",
        "",
        "| Benchmark | Model | Agent | Valid trials | Module success | API failure attempts | Mean ms 均值 / 极差 | P95 ms 均值 / 极差 | Cost/round 均值 / 极差 | 3-round cost |",
        "|---|---|---|---:|---:|---:|---:|---:|---:|---:|",
    ])
    for item in loaded:
        success = f"{item.get('valid_trial_completed', 0)}/{item.get('valid_trials', 0)}"
        lines.append(
            f"| {item.get('benchmark')} | {item.get('model')} | {item.get('agent')} | {item.get('valid_trials', 0)} | "
            f"{success} | {item.get('api_failure_attempts', 0)} | {spread(item, 'latency_ms_mean', number)} | "
            f"{spread(item, 'latency_ms_p95', number)} | {spread(item, 'cost_usd', money)} | {money(item.get('cost_usd'))} |"
        )

    lines.extend(["", "## 完整性与失败统计", ""])
    if not loaded:
        lines.append("- 正式矩阵尚未生成 summary。")
    for item in loaded:
        lines.append(
            f"- `{item.get('benchmark')}/{item.get('model')}/{item.get('agent')}`: "
            f"有效实验 `{item.get('valid_trials', 0)}/{item.get('expected_valid_trials', 0)}`，"
            f"完整任务 `{item.get('complete_tasks', 0)}/{item.get('sample_size', 0)}`，"
            f"可评分实验 `{item.get('scorable_trials', item.get('valid_trials', 0))}`，"
            f"失败类型 `{json.dumps(item.get('failure_types', {}), ensure_ascii=False, sort_keys=True)}`。"
        )

    revisions = sorted({str(item.get("benchmark_revision")) for item in loaded if item.get("benchmark_revision")})
    seeds = sorted({str(item.get("seed")) for item in loaded if item.get("seed") is not None})
    lines.extend([
        "",
        "## 可复现信息",
        "",
        f"- Claude Code：`{manifest.get('claude_version') or version(['claude', '--version'])}`",
        f"- Codex：`{manifest.get('codex_version') or version(['codex', '--version'])}`",
        f"- Benchmark revisions：`{', '.join(revisions) or 'pending'}`",
        f"- Sampling seeds：`{', '.join(seeds) or 'pending'}`",
        "- DABench：全部 257；T2RBench：从当前固定 release 中输入完整的 324 条任务按语言比例确定性采样 300；VisEval：single/multiple 各 150；PLOTCRAFT：simple/middle/hard 各 100。",
        "- PLOTCRAFT 裁判 prompt 固定到 Qwen3-Coder commit `33bc6aabd7791ad7b32f7e92104f11f2359ba890`，运行内容 SHA256 `89c00237387c2f42b24041f732957e602ec83a6cfd46ce1335a8d3b7524a3f27`。",
        "- PLOTCRAFT 生成 prompt 对超宽表使用有界结构预览，完整数据文件仍保留在隔离任务目录；超大画布仅在发送视觉裁判时等比例缩放，原始评测产物不变。",
        "- 正式矩阵以并发 4 启动；长尾恢复阶段按任务并发提高到 12。所有续跑均使用相同样本、task/trial 键和 `--resume`，已完成结果不重跑。",
        "- 每条结果保存 task、trial、model、prompt hash、延迟、token、成本、失败类型和产物路径；数据集目录与运行结果目录均被 Git 忽略，不进入代码 PR。",
        "- Codex 因当前内核禁用 user namespace，使用 `danger-full-access` 运行于每任务隔离目录；prompt 禁止写入和联网。Claude Code 使用 `--bare`、只读工具白名单并禁止写入/网络工具。",
        "- `src` 审计与核心改动说明见 `packages/tableflow-bench/SRC_AUDIT.md`，旧结果复用决策见 `packages/tableflow-bench/REUSE_MANIFEST.md`。",
        "",
    ])
    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text("\n".join(lines), encoding="utf-8")


if __name__ == "__main__":
    main()
