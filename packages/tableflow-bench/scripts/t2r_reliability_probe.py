"""Repeat the exact prior T2R 50 tasks with bounded execution reliability fixes."""

import argparse
from collections import Counter
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time

from dabench_execution_probe import MODEL, REPO, choose_gateway
from dabench_format_probe import digest, gateway_accounting
from dabench_full_probe import validate_pairs
from t2r_recovery_probe import metrics, summarize as base_summarize
from tableflow_bench.analysis.common import load_jsonl, write_jsonl
from tableflow_bench.analysis.evaluation import require_matching_protocol
from tableflow_bench.analysis.runner import _task_sources, run


def prepare(previous, output):
    old = json.loads((previous / "experiment_manifest.json").read_text())
    sample = load_jsonl(previous / "selected_tasks.jsonl")
    ids = [f"{t['language']}-{t['index']}" for t in sample]
    if len(ids) != 50 or len(set(ids)) != 50 or ids != old["selected_ids"]:
        raise ValueError("previous sample is not the frozen 50-task set")
    rows_path = previous / "analysis/t2rbench/our" / MODEL / "results.jsonl"
    rows = load_jsonl(rows_path)
    validate_pairs(rows, ids, [1])
    require_matching_protocol(rows)
    tracked = subprocess.check_output(["git", "ls-files", "src/tableflow/analysis", "src/tableflow/core", "packages/tableflow-bench"], cwd=REPO, text=True).splitlines()
    paths = set(p for p in tracked if p.endswith(".py"))
    paths.update(str(p.relative_to(REPO)) for p in (REPO / "src/tableflow/analysis").rglob("*.py"))
    paths.add(str(Path(__file__).relative_to(REPO)))
    code = {p: digest(REPO / p) for p in sorted(paths)}
    if code["packages/tableflow-bench/analysis/src/analysis/scorer.py"] != old["code_hashes"]["packages/tableflow-bench/analysis/src/analysis/scorer.py"]:
        raise ValueError("scoring must remain unchanged for this comparison")
    manifest = {**old, "code_hashes": code, "previous_probe": str(previous.resolve()),
                "previous_results_sha256": digest(rows_path), "sample_sha256": digest(previous / "selected_tasks.jsonl"),
                "selection": "exactly reuse the frozen previous 50 tasks, including the valid failure; no new selection",
                "execution_budget": "extended", "max_turns_outer": 40,
                "changes": ["typed JSON result normalization", "gzip snapshots: 256 MiB decoded / 64 MiB compressed",
                            "extended route budgets, 6 Python calls per attempt, 40-turn outer cap"],
                "caveat": "bundled intervention, cannot identify the separate causal effect of each fix"}
    path = output / "experiment_manifest.json"
    if path.exists():
        if json.loads(path.read_text()) != manifest or load_jsonl(output / "selected_tasks.jsonl") != sample:
            raise ValueError("frozen rerun changed")
    else:
        output.mkdir(parents=True, exist_ok=False)
        path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        (output / "selected_tasks.jsonl").write_bytes((previous / "selected_tasks.jsonl").read_bytes())
        (output / "gateway_manifest.json").write_bytes((previous / "gateway_manifest.json").read_bytes())
        write_jsonl(output / "previous_our.jsonl", rows)
        for agent in ("our", "claude", "codex"):
            (output / f"historical_{agent}.jsonl").write_bytes((previous / f"historical_{agent}.jsonl").read_bytes())
    return manifest


def check_large(output):
    from tableflow.analysis.tools.datasets import DatasetSession
    from tableflow.analysis.tools.local_executor import LocalAnalysisExecutor
    tasks = load_jsonl(output / "selected_tasks.jsonl")
    checks = []
    # Two distinct tables caused the three historical 64 MiB failures.
    for task_id in ("en-62", "en-72"):
        task = next(t for t in tasks if f"{t['language']}-{t['index']}" == task_id)
        source = _task_sources(REPO / "packages/tableflow-bench/analysis/data/raw", task)[1][0]
        session = DatasetSession(source.parent)
        dataset = session.load({"path": source.name})
        executor = LocalAnalysisExecutor(output / "offline_large_checks" / task_id, timeout=120)
        result = executor.execute(session, "result = {'rows': len(df), 'columns': len(df.columns)}", {"data": dataset.handle})
        assert result["ok"], result.get("error")
        assert result["result"] == {"rows": len(dataset.frame), "columns": len(dataset.frame.columns)}
        record = json.loads((Path(result["artifact_path"]) / "manifest.json").read_text())
        checks.append({"task_id": task_id, "result": result["result"], "input": record["datasets"]["data"],
                       "duration_ms": result["duration_ms"]})
    (output / "large_preflight.json").write_text(json.dumps({"ready": True, "checks": checks}, indent=2), encoding="utf-8")
    print(json.dumps({"large_checks": checks}, ensure_ascii=False))


def summarize(output, manifest):
    summary = base_summarize(output, manifest)
    old = metrics(load_jsonl(output / "previous_our.jsonl"))
    summary["previous_optimized_our"] = old
    root = output / "analysis/t2rbench/our" / MODEL / "artifacts/trial-1/sdk_runs"
    counts, errors = Counter(), Counter()
    normalizations = Counter()
    for path in root.glob("*/result.json"):
        art = json.loads(path.read_text()).get("_meta", {}).get("artifacts", {})
        for key in ("evidence_hard_limit_reached", "evidence_soft_limit_reached", "parse_error"):
            counts[key] += bool(art.get(key))
    for path in root.glob("*/executions/**/outcome.json"):
        item = json.loads(path.read_text())
        if not item.get("ok"):
            error = item.get("error") or {}
            errors[f"{error.get('type')}: {str(error.get('message', ''))[:160]}"] += 1
        for key, value in (item.get("normalization") or {}).items():
            if isinstance(value, int):
                normalizations[key] += value
    summary.update(budget_events=dict(counts), execution_errors=dict(errors), normalized_values=dict(normalizations))
    report = output / "report.md"
    text = report.read_text()
    text = text.replace("本轮不修改产品核心、工具预算或评分算法。", "本轮修改结果序列化、大表传输和预算档位；评分算法保持不变。")
    text += "\n## 与上一轮相同 50 题比较\n\n"
    text += "| 方案 | AVG 代理分 | NAC | ICC | GEC | 完成率 | 平均耗时/题 | 估算 cost/题 USD | 总估算 cost USD |\n|---|---:|---:|---:|---:|---:|---:|---:|---:|\n"
    for label, m in [("上轮优化版", old)] + ([("本轮可靠性优化", summary["results"]["optimized_our"])] if summary["valid_trials"] else []):
        text += f"| {label} | {m['avg']:.2%} | {m['nac']:.2%} | {m['icc']:.2%} | {m['gec']:.2%} | {m['completion_rate']:.2%} | {(m['latency_ms_mean'] or 0)/1000:.2f}s | ${m['mean_cost_usd_estimate']:.6f} | ${m['cost_usd']:.6f} |\n"
    if summary["complete"]:
        new = summary["results"]["optimized_our"]
        summary["delta_vs_previous"] = {"avg_pp": (new["avg"]-old["avg"])*100,
                                         "cost_pct": (new["cost_usd"]/old["cost_usd"]-1)*100,
                                         "time_pct": (new["latency_ms_mean"]/old["latency_ms_mean"]-1)*100}
        text += f"\n同口径 AVG 变化 {summary['delta_vs_previous']['avg_pp']:+.2f} 个百分点；估算 cost 变化 {summary['delta_vs_previous']['cost_pct']:+.2f}%；正常完成任务平均耗时变化 {summary['delta_vs_previous']['time_pct']:+.2f}%。\n"
    text += ("\n## 本轮改动和边界\n\n"
             "- 同一 50 题、同一网关和模型、同一评分器，每题一次；三项同时修改，不能分别归因。未修改默认预算档位，本轮显式启用 extended。\n"
             "- NaN/Infinity 转 null 并附带警告和路径；NumPy 标量转原生类型；非字符串键映射转 typed key/value entries，避免键碰撞。不将缺失值当作零，不将任意对象转成字符串。\n"
             "- 本地输入为 gzip 压缩的完整 pandas table JSON：压缩上限64 MiB、解压上限256 MiB；仍有会话内存与子进程内存限制，不抽样或截断数据。Docker 输入保持原限制。\n"
             "- extended: quick/standard/expanded 工具硬上限10/24/40，路由轮数14/30/40；外层上限40，Python最多6次/attempt，单次60秒。全局尝试仍有限制，默认 balanced 不变。\n"
             f"- 触及硬上限 {counts['evidence_hard_limit_reached']} 题，软上限 {counts['evidence_soft_limit_reached']} 题。上轮对应9和18题。\n"
             f"- 执行错误统计：{dict(errors)}。归一化统计：{dict(normalizations)}。\n"
             "- 分数是报告覆盖代理，不是事实正确率；归一化和更大预算不保证报告论证正确。成本使用统一费率估算，不是网关实付账单。\n")
    report.write_text(text, encoding="utf-8")
    (output / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--previous", type=Path, default=REPO / "runs/t2r-low50-sonnet-20260922")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--check-large", action="store_true")
    parser.add_argument("--run", action="store_true")
    args = parser.parse_args(); args.output = args.output.resolve()
    manifest = prepare(args.previous, args.output)
    summarize(args.output, manifest)
    if args.check_large:
        if (args.output / "large_preflight.json").exists():
            raise ValueError("large table check already recorded")
        check_large(args.output)
    if not args.run:
        return
    if (args.output / "timing.json").exists():
        raise ValueError("already started; do not duplicate paid trials")
    if not json.loads((args.output / "large_preflight.json").read_text()).get("ready"):
        raise ValueError("run the offline large-table check first")
    choose_gateway(args.output)
    os.environ.update({"INSIGHT_EXECUTION_BACKEND": "local", "INSIGHT_EXECUTION_BUDGET": "extended", "TABLE_ANALYSIS_MAX_TURNS": "40"})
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
