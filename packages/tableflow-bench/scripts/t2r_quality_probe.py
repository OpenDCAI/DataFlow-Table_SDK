"""Effect-only same-50 probe; archive this checkpoint before any efficiency work."""

import argparse
from collections import Counter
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
from t2r_recovery_probe import metrics, summarize as base_summarize
from tableflow_bench.analysis.common import load_jsonl, write_jsonl
from tableflow_bench.analysis.evaluation import require_matching_protocol
from tableflow_bench.analysis.runner import run


def prepare(previous, output):
    old = json.loads((previous / "experiment_manifest.json").read_text())
    sample = load_jsonl(previous / "selected_tasks.jsonl")
    ids = [f"{t['language']}-{t['index']}" for t in sample]
    if len(ids) != 50 or len(set(ids)) != 50 or ids != old["selected_ids"]:
        raise ValueError("requires the exact previous 50-task sample")
    previous_results = previous / "analysis/t2rbench/our" / MODEL / "results.jsonl"
    rows = load_jsonl(previous_results)
    validate_pairs(rows, ids, [1]); require_matching_protocol(rows)
    tracked = subprocess.check_output(["git", "ls-files", "src/tableflow/analysis", "src/tableflow/core", "packages/tableflow-bench"], cwd=REPO, text=True).splitlines()
    paths = {p for p in tracked if p.endswith(".py")}
    paths.update(str(p.relative_to(REPO)) for p in (REPO / "src/tableflow/analysis").rglob("*.py"))
    paths.add(str(Path(__file__).relative_to(REPO)))
    code = {p: digest(REPO / p) for p in sorted(paths)}
    for key in ("packages/tableflow-bench/analysis/src/analysis/scorer.py", "packages/tableflow-bench/analysis/src/analysis/evaluation.py"):
        if code[key] != old["code_hashes"][key]:
            raise ValueError("scoring/serialization changed; cannot use the frozen comparison")
    manifest = {**old, "phase": "effect_only", "stop_after": "archive_effect_round",
                "previous_probe": str(previous.resolve()), "previous_results_sha256": digest(previous_results),
                "sample_sha256": digest(previous / "selected_tasks.jsonl"), "code_hashes": code,
                "quality_mode": "checked", "quality_repair_limit_per_attempt": 1,
                "execution_budget": "extended", "max_turns_outer": 40,
                "changes": ["coverage checklist", "actual-tool evidence references", "deterministic registered-claim validation",
                            "at most one no-data-tool repair on detected issues"],
                "unchanged": ["model and gateway", "data/code execution limits", "route budgets", "scorer", "report serializer"],
                "caveat": "single repeat trial, quality schema/checks add overhead; no efficiency optimization in this phase"}
    path = output / "experiment_manifest.json"
    if path.exists():
        if json.loads(path.read_text()) != manifest or (output / "selected_tasks.jsonl").read_bytes() != (previous / "selected_tasks.jsonl").read_bytes():
            raise ValueError("frozen experiment changed")
    else:
        output.mkdir(parents=True, exist_ok=False)
        path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        (output / "selected_tasks.jsonl").write_bytes((previous / "selected_tasks.jsonl").read_bytes())
        (output / "gateway_manifest.json").write_bytes((previous / "gateway_manifest.json").read_bytes())
        write_jsonl(output / "previous_our.jsonl", rows)
        for agent in ("our", "claude", "codex"):
            (output / f"historical_{agent}.jsonl").write_bytes((previous / f"historical_{agent}.jsonl").read_bytes())
    return manifest


def quality_statistics(root):
    statuses, issue_types, before_types = Counter(), Counter(), Counter()
    verified_before = verified_after = clean_before = clean_after = audited = 0
    for path in root.glob("artifacts/trial-1/sdk_runs/*/result.json"):
        audit = json.loads(path.read_text()).get("_meta", {}).get("artifacts", {}).get("quality_audit") or {}
        if not audit:
            statuses["not_reached"] += 1
            continue
        audited += 1
        statuses[audit.get("repair_status", "unknown")] += 1
        before, after = audit.get("before", {}), audit.get("after", {})
        verified_before += before.get("checked_claims", 0); verified_after += after.get("checked_claims", 0)
        clean_before += before.get("status") == "registered_checks_passed"
        clean_after += after.get("status") == "registered_checks_passed"
        for item in before.get("issues", []):
            before_types[item.get("type")] += 1
        for item in after.get("issues", []):
            issue_types[item.get("type")] += 1
    return {"audited_tasks": audited, "repair_status": dict(statuses), "passed_before": clean_before,
            "passed_after": clean_after, "checked_claims_before": verified_before, "checked_claims_after": verified_after,
            "issues_before": dict(before_types), "issues_after": dict(issue_types),
            "limitation": "registered-claim arithmetic only, not independent factual accuracy or semantic coverage"}


def summarize(output, manifest):
    summary = base_summarize(output, manifest)
    previous = load_jsonl(output / "previous_our.jsonl")
    old = metrics(previous)
    summary["previous_reliability_our"] = old
    root = output / "analysis/t2rbench/our" / MODEL
    summary["quality"] = quality_statistics(root)
    report = output / "report.md"
    text = report.read_text().replace("本轮不修改产品核心、工具预算或评分算法。", "本轮仅做效果优化；工具预算和评分不变。")
    text += "\n## 效果轮：同题上一轮对比\n\n| 方案 | AVG代理分 | 完成率 | 平均时间/题 | P95 | 估算USD/题 | 估算总USD |\n|---|---:|---:|---:|---:|---:|---:|\n"
    for name, values in [("上轮可靠性优化", old)] + ([("本轮效果优化", summary['results']['optimized_our'])] if summary['valid_trials'] else []):
        text += f"| {name} | {values['avg']:.2%} | {values['completion_rate']:.2%} | {(values['latency_ms_mean'] or 0)/1000:.2f}s | {(values['latency_ms_p95'] or 0)/1000:.2f}s | ${values['mean_cost_usd_estimate']:.6f} | ${values['cost_usd']:.6f} |\n"
    if summary["complete"]:
        fresh = load_jsonl(root / "results.jsonl")
        indexed = {r['task_id']: r for r in previous}
        new = summary['results']['optimized_our']
        summary['delta_vs_previous'] = {"avg_pp": (new['avg']-old['avg'])*100,
                                        "cost_pct": (new['cost_usd']/old['cost_usd']-1)*100,
                                        "time_pct": (new['latency_ms_mean']/old['latency_ms_mean']-1)*100,
                                        "improved_tasks": sum(r['avg']>indexed[r['task_id']]['avg'] for r in fresh),
                                        "declined_tasks": sum(r['avg']<indexed[r['task_id']]['avg'] for r in fresh)}
        text += f"\n同题AVG变化 {summary['delta_vs_previous']['avg_pp']:+.2f}pp，估算cost变化 {summary['delta_vs_previous']['cost_pct']:+.2f}%，正常完成平均时间变化 {summary['delta_vs_previous']['time_pct']:+.2f}%。\n"
        write_jsonl(output / "paired_changes.jsonl", [{"task_id": r['task_id'], "before_avg": indexed[r['task_id']]['avg'],
                    "after_avg": r['avg'], "delta": r['avg']-indexed[r['task_id']]['avg'], "failure_type": r.get('failure_type')} for r in fresh])
    text += ("\n## 效果轮检查与存档边界\n\n"
             "- coverage来自用户问题，facts引用实际成功工具结果；校验函数不读取gold。analysis_checks不参与T2R正文评分。\n"
             "- 对登记的差值、比例、均值、极值和有序趋势进行本地复算；检查quote是否存在于报告、引用是否有效、缺失数据是否披露。\n"
             "- 至多一次无数据工具的修正；费用纳入实验。修正失败保留原报告，不因可选修正的API错误丢弃或重跑有效主实验。\n"
             "- 检查不证明未登记文字、单位语义、方法选择或所有问题覆盖均正确；不能把通过检查的报告数当作事实准确率。\n"
             f"- 检查统计：{json.dumps(summary['quality'], ensure_ascii=False)}\n"
             "- 保持extended预算、单次Python60秒/每attempt6次、外层40轮及同一ONEAPI网关。未做紧凑schema、缓存或上下文降本改造。\n"
             "- 完成后冻结为效果轮快照并停止；效率轮尚未实施，也未启动效率轮模型评测。\n")
    report.write_text(text, encoding="utf-8")
    (output / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    return summary


def archive(output, manifest):
    if (output / "archive_manifest.json").exists():
        raise ValueError("archive already exists")
    if not json.loads((output / "summary.json").read_text()).get("complete"):
        raise ValueError("cannot archive incomplete evaluation as complete")
    changed = [path for path, value in manifest['code_hashes'].items() if digest(REPO / path) != value]
    if changed:
        raise ValueError(f"evaluated code changed: {changed}")
    launch = json.loads((output / "launch.json").read_text())
    files = {}
    for path in sorted(output.rglob("*")):
        if path.is_file():
            with path.open("rb") as stream:
                checksum = hashlib.file_digest(stream, "sha256").hexdigest()
            files[str(path.relative_to(output))] = {"sha256": checksum, "size_bytes": path.stat().st_size}
    (output / "archive_manifest.json").write_text(json.dumps({"status": "complete_paused_before_efficiency",
        "archived_utc": datetime.now(timezone.utc).isoformat(), "code_commit": launch['code_commit'],
        "files": files, "next_phase": "not_started"}, indent=2), encoding="utf-8")
    print(json.dumps({"archive": str(output), "code_commit": launch['code_commit'], "files": len(files), "efficiency_started": False}))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--previous", type=Path, default=REPO / "runs/t2r-reliability50-sonnet-20260922")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--run", action="store_true")
    parser.add_argument("--archive", action="store_true")
    args = parser.parse_args(); args.output = args.output.resolve()
    if (args.output / "archive_manifest.json").exists():
        raise ValueError("archived run is immutable; use a new output directory")
    manifest = prepare(args.previous, args.output)
    summarize(args.output, manifest)
    if args.archive:
        archive(args.output, manifest)
        return
    if not args.run:
        return
    if (args.output / "timing.json").exists():
        raise ValueError("already started; no duplicate paid trials")
    dirty = subprocess.check_output(["git", "status", "--porcelain", "--untracked-files=no"], cwd=REPO, text=True)
    if dirty:
        raise ValueError("commit tracked code before launching an archived evaluation")
    choose_gateway(args.output)
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=REPO, text=True).strip()
    (args.output / "launch.json").write_text(json.dumps({"code_commit": commit, "quality_mode": "checked", "efficiency_started": False}, indent=2))
    subprocess.run(["git", "archive", "--format=tar.gz", f"--output={args.output / 'evaluated-code.tar.gz'}", commit,
                    "src/tableflow/analysis", "src/tableflow/core", "packages/tableflow-bench"], cwd=REPO, check=True)
    os.environ.update({"INSIGHT_EXECUTION_BACKEND": "local", "INSIGHT_EXECUTION_BUDGET": "extended",
                       "INSIGHT_QUALITY_MODE": "checked", "TABLE_ANALYSIS_MAX_TURNS": "40"})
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
    print(json.dumps({"complete": summary['complete'], "results": summary['results'], "quality": summary['quality']}, ensure_ascii=False))


if __name__ == "__main__":
    main()
