"""Complete the DABench release by reusing the frozen optimized 100-task run."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import time

from dabench_execution_probe import MODEL, REPO, choose_gateway
from dabench_format_probe import digest, gateway_accounting, rescore
from tableflow_bench.analysis.common import load_jsonl, write_jsonl
from tableflow_bench.analysis.evaluation import EVALUATION_PROTOCOL, require_matching_protocol
from tableflow_bench.analysis.preflight import load_dabench
from tableflow_bench.analysis.runner import run
from tableflow_bench.analysis.scorer import SCORING_VERSION, aggregate


def validate_pairs(rows, ids, trials):
    expected = {(str(task_id), trial) for task_id in ids for trial in trials}
    actual = {(str(r["task_id"]), r["trial_index"]) for r in rows}
    if len(actual) != len(rows) or actual != expected:
        raise ValueError("incomplete, duplicate or unexpected task/trial pairs")
    if any(r.get("valid_trial") is False for r in rows):
        raise ValueError("API-invalid rows must not be reused")


def prepare(previous, source, output):
    tasks = {str(t["id"]): t for t in load_dabench(REPO / "packages/tableflow-bench/analysis/data/raw/DABench")}
    if len(tasks) != 257:
        raise ValueError("expected the 257-task DABench release")
    code = json.loads((previous / "code_manifest.json").read_text())
    if any(digest(REPO / path) != value for path, value in code.items()):
        raise ValueError("code changed since the optimized 100-task run")
    files, reused = {}, []
    for cohort in ("repeat50", "holdout50"):
        path = previous / cohort / "analysis/dabench/our" / MODEL / "results.jsonl"
        rows = load_jsonl(path)
        ids = [str(r["id"]) for r in load_jsonl(previous / cohort / "selected_tasks.jsonl")]
        validate_pairs(rows, ids, [1])
        require_matching_protocol(rows)
        reused.extend({**r, "reuse_source": str(path.resolve())} for r in rows)
        files[str(path.resolve())] = digest(path)
    reused_ids = {str(r["task_id"]) for r in reused}
    if len(reused) != 100 or len(reused_ids) != 100 or not reused_ids <= tasks.keys():
        raise ValueError("reuse requires 100 unique release tasks")
    remaining = sorted(tasks.keys() - reused_ids, key=int)
    baselines = {}
    for agent in ("our", "claude", "codex"):
        path = source / "analysis/dabench" / agent / MODEL / "results.jsonl"
        rows = load_jsonl(path)
        validate_pairs(rows, tasks, [1, 2, 3])
        if any(r.get("model") != MODEL for r in rows):
            raise ValueError("historical model mismatch")
        baselines[agent] = rescore(rows, tasks)
        files[str(path.resolve())] = digest(path)
    gateway = json.loads((previous / "gateway_manifest.json").read_text())
    manifest = {"model": MODEL, "trials": 1, "concurrency": 50, "total_tasks": 257,
                "reused_tasks": 100, "new_tasks": len(remaining), "remaining_ids": remaining,
                "reused_ids": sorted(reused_ids, key=int), "previous": str(previous.resolve()),
                "scoring_version": SCORING_VERSION, "evaluation_protocol": EVALUATION_PROTOCOL,
                "source_hashes": files, "code_hashes": code, "gateway": gateway,
                "script_sha256": digest(__file__),
                "selection": "all release tasks excluding exactly the 100 optimized completed trials; no correctness filter"}
    manifest_path = output / "experiment_manifest.json"
    if manifest_path.exists():
        if json.loads(manifest_path.read_text()) != manifest:
            raise ValueError("frozen experiment changed")
        validate_pairs(load_jsonl(output / "reused_results.jsonl"), reused_ids, [1])
        if load_jsonl(output / "remaining_tasks.jsonl") != [{"id": t} for t in remaining]:
            raise ValueError("frozen remaining task sample changed")
    else:
        output.mkdir(parents=True, exist_ok=False)
        manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        (output / "gateway_manifest.json").write_text(json.dumps(gateway, indent=2), encoding="utf-8")
        write_jsonl(output / "remaining_tasks.jsonl", [{"id": t} for t in remaining])
        write_jsonl(output / "reused_results.jsonl", reused)
        for agent, rows in baselines.items():
            write_jsonl(output / f"historical_{agent}_v3.jsonl", rows)
    return manifest, tasks


def metrics(rows):
    result = aggregate(rows)
    result.update(correct_trials=sum(r.get("exact_match") == 1 for r in rows),
                  mean_cost_usd_estimate=result["cost_usd"] / len(rows) if rows else None,
                  accuracy_each_trial={str(t): aggregate([r for r in rows if r["trial_index"] == t])["accuracy"]
                                       for t in sorted({r["trial_index"] for r in rows})})
    return result


def summarize(output, manifest):
    reused = load_jsonl(output / "reused_results.jsonl")
    run_root = output / "analysis/dabench/our" / MODEL
    fresh = load_jsonl(run_root / "results.jsonl")
    pairs = {(str(r["task_id"]), r["trial_index"]) for r in fresh}
    if len(pairs) != len(fresh) or any(t not in manifest["remaining_ids"] or trial != 1 for t, trial in pairs):
        raise ValueError("invalid new task/trial pairs")
    combined = reused + fresh
    write_jsonl(output / "combined_results.jsonl", combined)
    complete = len(fresh) == manifest["new_tasks"]
    sources = {f"historical_{a}": load_jsonl(output / f"historical_{a}_v3.jsonl") for a in ("our", "claude", "codex")}
    if complete:
        validate_pairs(combined, manifest["reused_ids"] + manifest["remaining_ids"], [1])
        sources["optimized_our"] = combined
    attempts = load_jsonl(run_root / "attempts.jsonl")
    previous = Path(manifest["previous"])
    prior_times = [json.loads((previous / c / "timing.json").read_text())["wall_seconds"] for c in ("repeat50", "holdout50")]
    timing = json.loads((output / "timing.json").read_text()) if (output / "timing.json").exists() else None
    usage = load_jsonl(output / "gateway_usage.jsonl")
    raw_costs = [(r.get("usage") or {}).get("cost") for r in usage]
    summary = {"complete": complete, "completed_new": len(fresh), "expected_new": manifest["new_tasks"],
               "total_valid_trials": len(combined), "results": {k: metrics(rows) for k, rows in sources.items()},
               "reused": metrics(reused), "new": metrics(fresh), "timing_new": timing,
               "previous_batch_wall_seconds": sum(prior_times),
               "all_batch_wall_seconds": sum(prior_times) + timing["wall_seconds"] if timing else None,
               "api_failure_attempts_new": sum(bool(r.get("api_failure")) for r in attempts),
               "new_attempts_cost_usd_estimate": sum(float(r.get("cost_usd") or 0) for r in attempts),
               "gateway_request_count_new": len(usage),
               "gateway_cost_raw_new": sum(v for v in raw_costs if isinstance(v, (float, int))),
               "gateway_cost_units": "unverified, not a USD bill",
               "unscorable_task_ids": sorted({str(r['task_id']) for r in combined if r.get('score_status')=='unscorable_label'})}
    if complete:
        summary["exceeds_historical_mean"] = {a: summary["results"]["optimized_our"]["accuracy"] > summary["results"][f"historical_{a}"]["accuracy"] for a in ("claude", "codex")}
    text = ["## DABench 全量汇总", "", f"模型：`{MODEL}`；Our 当前配置每题 1 次、并发 50。复用 100 题，补跑 {len(fresh)}/157 题，总计 {len(combined)}/257。",
            "网关延续 ONEAPI，API 模型别名 `Claude Sonnet 5`。历史对照每题 3 次，新旧统一按 v3 评分。", "",
            "| 方案 | 覆盖题数 | 有效实验 | 可评分实验 | 准确率 | 字段准确率 | 平均用时/题 | P95/题 | 估算 cost/题 USD | 估算总 cost USD |",
            "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
    labels = {"historical_our": "历史 Our", "historical_claude": "历史 CC", "historical_codex": "历史 Codex", "optimized_our": "优化后 Our"}
    for name, m in summary["results"].items():
        text.append(f"| {labels[name]} | {len({r['task_id'] for r in sources[name]})} | {m['tasks']} | {m['scorable_trials']} | {m['accuracy']:.2%} | {m['answer_accuracy']:.2%} | {(m['latency_ms_mean'] or 0)/1000:.2f}s | {(m['latency_ms_p95'] or 0)/1000:.2f}s | ${m['mean_cost_usd_estimate']:.6f} | ${m['cost_usd']:.6f} |")
    text += ["", "历史总 cost 对应 771 次实验，Our 优化后对应 257 次；优先比较单题 cost，不能直接将总额当作效率差异。", "",
             "## 分批结果", "", "| 批次 | 实验数 | 可评分数 | 正确数 | 准确率 | 平均用时 | 估算 cost USD |", "|---|---:|---:|---:|---:|---:|---:|"]
    for label, rows in [("复用的 100 题", reused), ("新补跑的 157 题", fresh)]:
        m = metrics(rows)
        if rows:
            text.append(f"| {label} | {len(rows)} | {m['scorable_trials']} | {m['correct_trials']} | {m['accuracy']:.2%} | {(m['latency_ms_mean'] or 0)/1000:.2f}s | ${m['cost_usd']:.6f} |")
    text += ["", "## 口径与限制", "",
             "- 所有 257 题均运行；标签重复且无分组标识的题仍保留结果，但不进入准确率分母。对所有 agent 一致处理；报告可评分实验数，不能将不可评分等同答错。",
             "- 准确率=全字段正确实验/可评分实验；字段准确率=每题正确字段占比均值。运行失败仍计有效实验且得零分，API 失败尝试单独记录。",
             "- 平均用时和 P95 为完成任务的端到端单题耗时，非批次墙钟时间。成本包含该方案有效实验；失败 API 尝试和预检单列。",
             "- 标准化 cost=(input*3+output*15+cache_read*0.30+cache_write*3.75)/1e6 USD。这是固定费率估算，非 ONEAPI 实际账单。usage.cost 原始值另存，不假定其币种。",
             "- 当前配置的 100 题直接复用，没有挑选三次中最高分，没有重跑已正确或已错误的有效结果；157 题是严格补集，没有历史对错筛选。",
             "- 历史 CC/Codex 与当前 Our 非同期、不同网关，历史有三次而当前仅一次；全量覆盖不等于证明统计稳定的领先。原 50 题曾用于优化开发，完整 257 题不是完全未见的测试集。",
             f"- 不可评分题号：{summary['unscorable_task_ids']}。", ""]
    for name, m in summary["results"].items():
        values = list(m["accuracy_each_trial"].values())
        if len(values) > 1:
            text.append(f"- {labels[name]} 三次准确率：" + ", ".join(f"{v:.2%}" for v in values) + f"；极差 {(max(values)-min(values))*100:.2f} 个百分点。")
    if timing:
        text += ["", f"补跑墙钟时间 {timing['wall_seconds']:.2f}s；加上前两批总计 {summary['all_batch_wall_seconds']:.2f}s，不含预检与批次间处理。",
                 f"补跑 API 失败尝试：{summary['api_failure_attempts_new']}；补跑网关原始 usage.cost 合计：{summary['gateway_cost_raw_new']:.8f}（单位未验证）。"]
    if not complete:
        text += ["", "尚未补齐，不将当前部分结果作为全量分数。"]
    (output / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    (output / "report.md").write_text("\n".join(text) + "\n", encoding="utf-8")
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--previous", type=Path, default=REPO / "runs/dabench-format-v3-100-sonnet-20260922-final")
    parser.add_argument("--source", type=Path, default=REPO / "runs/analysis-rescore-v2-20260921-final")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--run", action="store_true")
    args = parser.parse_args()
    args.output = args.output.resolve()
    manifest, _ = prepare(args.previous, args.source, args.output)
    summarize(args.output, manifest)
    if not args.run:
        print(json.dumps({"reused": 100, "remaining": manifest["new_tasks"]}))
        return
    if (args.output / "timing.json").exists():
        raise ValueError("already started; do not repeat paid trials")
    choose_gateway(args.output)
    os.environ.update({"INSIGHT_EXECUTION_BACKEND": "local", "TABLE_ANALYSIS_MAX_TURNS": "26"})
    os.environ.pop("TABLE_PRICE_JSON", None)
    started = time.monotonic()
    timing = {"started_utc": datetime.now(timezone.utc).isoformat(), "wall_seconds": 0, "finished": False}
    (args.output / "timing.json").write_text(json.dumps(timing))
    try:
        with gateway_accounting(args.output / "gateway_usage.jsonl"):
            run(argparse.Namespace(agent="our", benchmark="dabench", model=MODEL,
                                   data_root=str(REPO / "packages/tableflow-bench/analysis/data/raw"),
                                   output_root=str(args.output / "analysis"), sample_size=None,
                                   task_ids_from_sample=str(args.output / "remaining_tasks.jsonl"), seed=20260923,
                                   concurrency=50, trials=1, max_api_attempts=3, resume=False))
        timing["finished"] = True
    finally:
        timing.update(wall_seconds=time.monotonic()-started, ended_utc=datetime.now(timezone.utc).isoformat())
        (args.output / "timing.json").write_text(json.dumps(timing, indent=2))
        summary = summarize(args.output, manifest)
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
