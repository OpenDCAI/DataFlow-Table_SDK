"""Frozen low-score T2RBench recovery probe using the optimized Analysis SDK."""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import subprocess
import time

from dabench_execution_probe import MODEL, REPO, choose_gateway
from dabench_format_probe import digest, gateway_accounting
from dabench_full_probe import validate_pairs
from tableflow_bench.analysis.common import load_jsonl, write_jsonl
from tableflow_bench.analysis.evaluation import EVALUATION_PROTOCOL, REPORT_SERIALIZER, score_outcome
from tableflow_bench.analysis.preflight import load_t2rbench
from tableflow_bench.analysis.runner import _task_id, _task_sources, run
from tableflow_bench.analysis.scorer import SCORING_VERSION, aggregate


def select_low_scores(rows, size=50, seed=20260924, threshold=0.60):
    groups = defaultdict(list)
    for row in rows:
        groups[str(row["task_id"])].append(row)
    candidates = []
    for task_id, trials in groups.items():
        if (len(trials) == 3 and {r["trial_index"] for r in trials} == {1, 2, 3}
                and all(r.get("valid_trial") is not False and isinstance(r.get("avg"), (float, int)) for r in trials)
                and sum(r["avg"] for r in trials) / 3 < threshold):
            candidates.append(task_id)
    if len(candidates) < size:
        raise ValueError("not enough eligible low-score tasks")
    selected = sorted(candidates, key=lambda t: hashlib.sha256(f"{seed}:{t}".encode()).hexdigest())[:size]
    return selected, len(candidates)


def prepare(source, output):
    data_root = REPO / "packages/tableflow-bench/analysis/data/raw"
    all_tasks = load_t2rbench(data_root / "TeleTableBench")
    tasks = {_task_id(t, "t2rbench"): t for t in all_tasks}
    runnable = {task_id: task for task_id, task in tasks.items() if _task_sources(data_root, task)[1]}
    historical, hashes = {}, {}
    for agent in ("our", "claude", "codex"):
        folder = source / "analysis/t2rbench" / agent / MODEL
        path = folder / "results.jsonl"
        rows = load_jsonl(path)
        sample = {_task_id(t, "t2rbench"): t for t in load_jsonl(folder / "sample.jsonl")}
        validate_pairs(rows, sample, [1, 2, 3])
        if any(tasks.get(k) != v for k, v in sample.items()):
            raise ValueError("historical and current release tasks differ")
        if any(r.get("model") != MODEL or r.get("evaluation_protocol") != EVALUATION_PROTOCOL for r in rows):
            raise ValueError("historical model/protocol mismatch")
        if agent == "our" and any(r.get("output_serializer") != REPORT_SERIALIZER for r in rows):
            raise ValueError("Our historical outputs require the generated-report-body serializer")
        historical[agent] = [{**r, "source_avg": r["avg"], "source_scoring_version": r["scoring_version"],
                              **score_outcome("t2rbench", r["prediction"], tasks[str(r["task_id"])], r.get("failure_type"))}
                             for r in rows]
        hashes[str(path.resolve())] = digest(path)
    selected, eligible = select_low_scores(historical["our"])
    if not set(selected) <= runnable.keys():
        raise ValueError("selected task data is missing")
    subsets = {agent: [r for r in rows if r["task_id"] in selected] for agent, rows in historical.items()}
    for rows in subsets.values():
        validate_pairs(rows, selected, [1, 2, 3])
    tracked = subprocess.check_output(["git", "ls-files", "src/tableflow/analysis", "src/tableflow/core", "packages/tableflow-bench"], cwd=REPO, text=True).splitlines()
    code = {p: digest(REPO / p) for p in tracked if p.endswith(".py")}
    code[str(Path(__file__).relative_to(REPO))] = digest(__file__)
    manifest = {
        "benchmark": "t2rbench", "model": MODEL, "trials": 1, "concurrency": 50, "seed": 20260924,
        "selection": "historical Our mean of three valid AVG scores < 0.60, hash-ranked by seed:task_id; no competitor selection",
        "threshold": 0.60, "eligible": eligible, "selected_ids": selected,
        "sample_languages": dict(Counter(tasks[t]["language"] for t in selected)),
        "historical_failed_trials_in_sample": sum(bool(r.get("failure_type")) for r in subsets["our"]),
        "scoring_version": SCORING_VERSION, "evaluation_protocol": EVALUATION_PROTOCOL,
        "metric_kind": "local_proxy_not_official", "output_serializer": REPORT_SERIALIZER,
        "source_hashes": hashes, "code_hashes": code, "runnable_release_count": len(runnable),
        "execution_backend": "local", "route_budgets": "unchanged", "max_turns_outer": 26,
    }
    path = output / "experiment_manifest.json"
    if path.exists():
        if json.loads(path.read_text()) != manifest:
            raise ValueError("frozen experiment changed; use a new output directory")
        if load_jsonl(output / "selected_tasks.jsonl") != [tasks[t] for t in selected]:
            raise ValueError("frozen sample changed")
    else:
        output.mkdir(parents=True, exist_ok=False)
        path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        write_jsonl(output / "selected_tasks.jsonl", [tasks[t] for t in selected])
        for agent, rows in subsets.items():
            write_jsonl(output / f"historical_{agent}.jsonl", rows)
        prior_gateway = REPO / "runs/dabench-full-v3-sonnet-20260922/gateway_manifest.json"
        (output / "gateway_manifest.json").write_bytes(prior_gateway.read_bytes())
    return manifest


def metrics(rows):
    stats = aggregate(rows)
    stats["completion_rate"] = stats["completed"] / len(rows) if rows else None
    stats["mean_cost_usd_estimate"] = stats["cost_usd"] / len(rows) if rows else None
    stats["avg_each_trial"] = {str(t): aggregate([r for r in rows if r["trial_index"] == t])["avg"]
                               for t in sorted({r["trial_index"] for r in rows})}
    return stats


def summarize(output, manifest):
    historical = {agent: load_jsonl(output / f"historical_{agent}.jsonl") for agent in ("our", "claude", "codex")}
    run_root = output / "analysis/t2rbench/our" / MODEL
    fresh = load_jsonl(run_root / "results.jsonl")
    pairs = {(r["task_id"], r["trial_index"]) for r in fresh}
    if len(pairs) != len(fresh) or any(t not in manifest["selected_ids"] or i != 1 for t, i in pairs):
        raise ValueError("unexpected new trials")
    complete = len(fresh) == 50
    stats = {f"historical_{a}": metrics(rows) for a, rows in historical.items()}
    if fresh:
        stats["optimized_our"] = metrics(fresh)
    attempts = load_jsonl(run_root / "attempts.jsonl")
    usage = load_jsonl(output / "gateway_usage.jsonl")
    timing = json.loads((output / "timing.json").read_text()) if (output / "timing.json").exists() else None
    outcomes = [json.loads(p.read_text()) for p in run_root.glob("artifacts/**/executions/**/outcome.json")]
    summary = {
        "complete": complete, "valid_trials": len(fresh), "expected_trials": 50,
        "metric_kind": "local_proxy_not_official", "results": stats, "timing": timing,
        "api_failed_attempts": sum(bool(r.get("api_failure")) for r in attempts),
        "all_attempts_cost_usd_estimate": sum(float(r.get("cost_usd") or 0) for r in attempts),
        "gateway_requests": len(usage),
        "gateway_reported_cost_raw": sum((r.get("usage") or {}).get("cost") or 0 for r in usage),
        "gateway_cost_units": "unverified; not a USD bill",
        "python_executions": len(outcomes), "python_successes": sum(r.get("ok") is True for r in outcomes),
    }
    if complete:
        summary["avg_delta_vs_historical"] = {a: stats["optimized_our"]["avg"] - stats[f"historical_{a}"]["avg"] for a in historical}
        summary["paired_task_deltas"] = [{"task_id": r["task_id"], "new_avg": r["avg"],
                                          "old_mean_avg": sum(x["avg"] for x in historical["our"] if x["task_id"] == r["task_id"]) / 3}
                                         for r in fresh]
    labels = {"historical_our": "历史 Our", "historical_claude": "历史 CC", "historical_codex": "历史 Codex", "optimized_our": "优化后 Our"}
    text = ["## T2RBench 50 条历史低分任务复测", "",
            f"Sonnet 单次复测，任务并发 50，已完成 {len(fresh)}/50。沿用 ONEAPI 和优化后的 Our Analysis，本轮不修改产品核心、工具预算或评分算法。", "",
            f"T2RBench 没有当前实现可用的逐题对错标签。本次以历史 Our 三次 AVG 均值低于 0.60 为低分标准，从 {manifest['eligible']} 条中固定抽取 50 条。语言分布：{manifest['sample_languages']}。该样本历史 Our 有 {manifest['historical_failed_trials_in_sample']}/150 次运行失败。", "",
            "## 汇总对比", "", "| 方案 | 次数/题 | AVG 代理分 | NAC | ICC | GEC | 运行完成率 | 平均耗时/题 | P95/题 | 估算 cost/题 USD | 估算总 cost USD |",
            "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
    for name, m in stats.items():
        text.append(f"| {labels[name]} | {1 if name=='optimized_our' else 3} | {m['avg']:.2%} | {m['nac']:.2%} | {m['icc']:.2%} | {m['gec']:.2%} | {m['completion_rate']:.2%} | {(m['latency_ms_mean'] or 0)/1000:.2f}s | {(m['latency_ms_p95'] or 0)/1000:.2f}s | ${m['mean_cost_usd_estimate']:.6f} | ${m['cost_usd']:.6f} |")
    text += ["", "历史每题三次、新运行每题一次，总成本覆盖不同实验次数；优先比较每题均值。平均时延与 P95 按正常完成任务统计，失败率另列。", ""]
    for name, m in stats.items():
        vals = list(m["avg_each_trial"].values())
        if len(vals) > 1:
            text.append(f"- {labels[name]} 各次 AVG：" + ", ".join(f"{v:.2%}" for v in vals) + f"；极差 {(max(vals)-min(vals))*100:.2f} 个百分点。")
    if complete:
        text += ["", "## 本次变化", ""]
        for a, delta in summary["avg_delta_vs_historical"].items():
            text.append(f"- 相对{labels['historical_'+a]}，AVG 变化 {delta*100:+.2f} 个百分点。")
        deltas = summary["paired_task_deltas"]
        text.append(f"- 相对历史 Our 同题三次均分：提升 {sum(r['new_avg'] > r['old_mean_avg'] for r in deltas)} 题，下降 {sum(r['new_avg'] < r['old_mean_avg'] for r in deltas)} 题，持平 {sum(r['new_avg'] == r['old_mean_avg'] for r in deltas)} 题。")
    if timing:
        text += ["", f"批次墙钟耗时 {timing['wall_seconds']:.2f}s，不含预检。API 失败尝试 {summary['api_failed_attempts']} 次。",
                 f"Python 执行 {len(outcomes)} 次，成功返回 {summary['python_successes']} 次。",
                 f"网关 usage.cost 原始累计 {summary['gateway_reported_cost_raw']:.8f}，单位未确认，不作为美元扣款。"]
    text += ["", "## 指标与限制", "",
             "- AVG=(NAC+ICC+GEC)/3。当前 NAC 为参考数字召回、ICC 为关键词覆盖、GEC 为结构/连贯性启发式组合，均是本地代理分，不是官方评测，不等于事实准确率或正确率。",
             "- Our 使用生成正文去重适配，排除输入问题回显、文件清单和运行元信息。历史与新结果使用同一适配和评分器；模型错误格式、needs_input 等按有效失败计零分，只有明确 API 错误可重试。",
             "- 标准化 cost=(input*3+output*15+cache_read*0.30+cache_write*3.75)/1e6 USD，使用固定比较费率。token 口径来自各 SDK/网关，不宣称是当前平台真实账单。预检单独记录。",
             "- 此样本由历史 Our 低分选择，不参考对手得分，但不是随机总体样本；存在回归均值效应。历史基线非同期且不同网关，本轮单次无稳定性估计。",
             "- Python 执行成功只证明计算程序运行，不证明报告事实正确。低分恢复是否为真实质量提升，需要结合执行证据和报告抽查，不能仅凭代理分宣称赶超。", ""]
    if not complete:
        text += ["尚未完成，不对部分结果作胜负结论。", ""]
    (output / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    (output / "report.md").write_text("\n".join(text), encoding="utf-8")
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=REPO / "runs/analysis-rescore-v2-20260921-final")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--run", action="store_true")
    args = parser.parse_args()
    args.output = args.output.resolve()
    manifest = prepare(args.source, args.output)
    summarize(args.output, manifest)
    if not args.run:
        print(json.dumps({k: manifest[k] for k in ('eligible','sample_languages','historical_failed_trials_in_sample')}))
        return
    if (args.output / "timing.json").exists():
        raise ValueError("already started; do not silently repeat paid trials")
    choose_gateway(args.output)
    os.environ.update({"INSIGHT_EXECUTION_BACKEND": "local", "TABLE_ANALYSIS_MAX_TURNS": "26"})
    os.environ.pop("TABLE_PRICE_JSON", None)
    start = time.monotonic()
    timing = {"started_utc": datetime.now(timezone.utc).isoformat(), "wall_seconds": 0, "finished": False}
    (args.output / "timing.json").write_text(json.dumps(timing))
    try:
        with gateway_accounting(args.output / "gateway_usage.jsonl"):
            run(argparse.Namespace(agent="our", benchmark="t2rbench", model=MODEL,
                                   data_root=str(REPO / "packages/tableflow-bench/analysis/data/raw"),
                                   output_root=str(args.output / "analysis"), sample_size=manifest["runnable_release_count"],
                                   task_ids_from_sample=str(args.output / "selected_tasks.jsonl"), seed=manifest["seed"],
                                   concurrency=50, trials=1, max_api_attempts=3, resume=False))
        timing["finished"] = True
    finally:
        timing.update(wall_seconds=time.monotonic()-start, ended_utc=datetime.now(timezone.utc).isoformat())
        (args.output / "timing.json").write_text(json.dumps(timing, indent=2))
        summary = summarize(args.output, manifest)
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
