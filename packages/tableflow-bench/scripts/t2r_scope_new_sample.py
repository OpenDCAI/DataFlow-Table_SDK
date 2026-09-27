"""Frozen disjoint T2R sample for the unchanged scoped compact Analysis build."""

import argparse
from collections import Counter
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import time

from dabench_execution_probe import MODEL, REPO
from dabench_format_probe import digest, gateway_accounting
from dabench_full_probe import validate_pairs
from t2r_efficiency_probe import configure_gateway
from t2r_recovery_probe import metrics
from tableflow_bench.analysis.common import load_jsonl, write_jsonl
from tableflow_bench.analysis.evaluation import EVALUATION_PROTOCOL, REPORT_SERIALIZER, score_outcome
from tableflow_bench.analysis.preflight import load_t2rbench, stratified_t2r
from tableflow_bench.analysis.runner import _task_id, _task_sources, run
from tableflow_bench.analysis.scorer import SCORING_VERSION


def select_new_tasks(tasks, excluded, size=50, seed=20260927):
    ids = [_task_id(task, "t2rbench") for task in tasks]
    if len(set(ids)) != len(ids):
        raise ValueError("duplicate task IDs")
    candidates = [task for task in tasks if _task_id(task, "t2rbench") not in excluded]
    if len(candidates) < size:
        raise ValueError("not enough new tasks")
    return stratified_t2r(candidates, size, seed), len(candidates)


def prepare(previous, source, output):
    old = json.loads((previous / "experiment_manifest.json").read_text())
    excluded_sample = load_jsonl(previous / "selected_tasks.jsonl")
    excluded = {_task_id(task, "t2rbench") for task in excluded_sample}
    if len(excluded) != 50:
        raise ValueError("expected 50 development tasks to exclude")
    core_hashes = {path: value for path, value in old["code_hashes"].items()
                   if path.startswith("src/") or path.endswith(("analysis/scorer.py", "analysis/evaluation.py"))}
    changed = [path for path, value in core_hashes.items() if digest(REPO / path) != value]
    if changed:
        raise ValueError(f"do not change the evaluated product/scorer: {changed}")
    data_root = REPO / "packages/tableflow-bench/analysis/data/raw"
    release = {_task_id(t, "t2rbench"): t for t in load_t2rbench(data_root / "TeleTableBench")}
    runnable = {key: task for key, task in release.items() if _task_sources(data_root, task)[1]}
    history, samples, source_hashes = {}, {}, {}
    for agent in ("our", "claude", "codex"):
        folder = source / "analysis/t2rbench" / agent / MODEL
        sample = load_jsonl(folder / "sample.jsonl")
        task_map = {_task_id(t, "t2rbench"): t for t in sample}
        if len(task_map) != len(sample) or any(release.get(key) != task for key, task in task_map.items()):
            raise ValueError("historical and current task definitions differ")
        rows = load_jsonl(folder / "results.jsonl")
        validate_pairs(rows, task_map, [1, 2, 3])
        if any(row.get("model") != MODEL or row.get("evaluation_protocol") != EVALUATION_PROTOCOL for row in rows):
            raise ValueError("historical model/protocol mismatch")
        if agent == "our" and any(row.get("output_serializer") != REPORT_SERIALIZER for row in rows):
            raise ValueError("historical report serializer mismatch")
        history[agent] = rows; samples[agent] = task_map
        for name in ("sample.jsonl", "results.jsonl"):
            source_hashes[str((folder / name).resolve())] = digest(folder / name)
    common = set.intersection(*(set(v) for v in samples.values())) & set(runnable)
    if len(common) != 300 or not excluded <= common:
        raise ValueError("expected common 300-task benchmark sample including excluded tasks")
    candidates = [runnable[key] for key in sorted(common)]
    selected, pool_count = select_new_tasks(candidates, excluded)
    selected_ids = [_task_id(t, "t2rbench") for t in selected]
    subsets = {}
    for agent, rows in history.items():
        subset = [r for r in rows if r["task_id"] in selected_ids]
        validate_pairs(subset, selected_ids, [1, 2, 3])
        subsets[agent] = [{**r, "source_scoring_version": r["scoring_version"], "source_avg": r["avg"],
                          **score_outcome("t2rbench", r["prediction"], release[r["task_id"]], r.get("failure_type"))}
                         for r in subset]
    old_sources = {str(p.resolve()) for task in excluded_sample for p in _task_sources(data_root, task)[1]}
    shared_tasks = sum(bool({str(p.resolve()) for p in _task_sources(data_root, task)[1]} & old_sources) for task in selected)
    input_hashes = {str(p.resolve()): digest(p) for task in selected for p in _task_sources(data_root, task)[1]}
    tracked = subprocess.check_output(["git", "ls-files", "src/tableflow/analysis", "src/tableflow/core", "packages/tableflow-bench"], cwd=REPO, text=True).splitlines()
    code_hashes = {path: digest(REPO / path) for path in tracked if path.endswith(".py")}
    code_hashes[str(Path(__file__).relative_to(REPO))] = digest(__file__)
    manifest = {"phase": "new_task_sample_unchanged_scoped_compact", "model": MODEL,
                "sample_size": 50, "trials": 1, "concurrency": 50, "seed": 20260927,
                "selection": "language-proportional deterministic sample of remaining common historical tasks; no outcome filter",
                "common_historical_tasks": len(common), "candidate_tasks": pool_count,
                "excluded_ids": sorted(excluded), "selected_ids": selected_ids,
                "sample_languages": dict(Counter(t["language"] for t in selected)),
                "tasks_sharing_input_sources_with_development": shared_tasks,
                "source": str(source.resolve()), "previous": str(previous.resolve()),
                "previous_sample_sha256": digest(previous / "selected_tasks.jsonl"),
                "source_hashes": source_hashes, "input_hashes": input_hashes, "code_hashes": code_hashes,
                "product_hashes_equal_previous": True, "scoring_version": SCORING_VERSION,
                "evaluation_protocol": EVALUATION_PROTOCOL, "output_serializer": REPORT_SERIALIZER,
                "efficiency_mode": "compact", "scope_mode": "declared", "execution_budget": "extended",
                "execution_backend": "local", "max_turns_outer": 40, "runnable_release_count": len(runnable)}
    path = output / "experiment_manifest.json"
    if path.exists():
        if json.loads(path.read_text()) != manifest or load_jsonl(output / "selected_tasks.jsonl") != selected:
            raise ValueError("frozen sample/configuration changed")
    else:
        output.mkdir(parents=True, exist_ok=False)
        path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        write_jsonl(output / "selected_tasks.jsonl", selected)
        (output / "previous_gateway_manifest.json").write_bytes((previous / "gateway_manifest.json").read_bytes())
        for agent, rows in subsets.items():
            write_jsonl(output / f"historical_{agent}.jsonl", rows)
    return manifest


def summarize(output, manifest):
    root = output / "analysis/t2rbench/our" / MODEL
    rows = load_jsonl(root / "results.jsonl")
    pairs = {(r["task_id"], r["trial_index"]) for r in rows}
    if len(pairs) != len(rows) or any(t not in manifest["selected_ids"] or i != 1 for t, i in pairs):
        raise ValueError("unexpected/duplicate result pairs")
    if rows and any(r.get("scoring_version") != SCORING_VERSION for r in rows):
        raise ValueError("mixed scoring versions")
    baselines = {agent: load_jsonl(output / f"historical_{agent}.jsonl") for agent in ("our", "claude", "codex")}
    stats = {f"historical_{agent}": metrics(rs) for agent, rs in baselines.items()}
    if rows:
        stats["current_our"] = metrics(rows)
    attempts = load_jsonl(root / "attempts.jsonl")
    usage = load_jsonl(output / "gateway_usage.jsonl")
    costs = [(r.get("usage") or {}).get("cost") for r in usage]
    costs = [v for v in costs if isinstance(v, (float, int))]
    timing_path = output / "timing.json"
    timing = json.loads(timing_path.read_text()) if timing_path.exists() else None
    runtime_modes, failures, hard_limits = Counter(), Counter(), 0
    for p in root.glob("artifacts/trial-1/sdk_runs/*/result.json"):
        art = json.loads(p.read_text()).get("_meta", {}).get("artifacts", {})
        cfg = art.get("runtime_config") or {}
        runtime_modes[f"{cfg.get('efficiency_mode')}/{cfg.get('scope_mode')}/{cfg.get('execution_budget')}"] += 1
        hard_limits += bool(art.get("evidence_hard_limit_reached"))
        for item in art.get("tool_errors", []):
            failures[str(item.get("error", ""))[:160]] += 1
    summary = {"complete": len(rows) == 50, "valid_trials": len(rows), "expected_trials": 50,
               "metric_kind": "local_proxy_not_official", "results": stats, "timing": timing,
               "sample_languages": manifest["sample_languages"], "excluded_overlap": 0,
               "source_shared_tasks": manifest["tasks_sharing_input_sources_with_development"],
               "runtime_modes": dict(runtime_modes), "hard_limit_tasks": hard_limits, "tool_errors": dict(failures),
               "api_failed_attempts": sum(bool(r.get("api_failure")) for r in attempts),
               "all_attempts_cost_usd_estimate": sum(r.get("cost_usd", 0) for r in attempts),
               "gateway_requests": len(usage), "gateway_statuses": dict(Counter(str(r.get("status") or r.get("error_type")) for r in usage)),
               "gateway_reported_cost_raw": sum(costs) if costs else None, "gateway_cost_units": "unverified, not a USD bill"}
    if summary["complete"]:
        summary["delta_vs_historical_pp"] = {agent: (stats["current_our"]["avg"] - stats[f"historical_{agent}"]["avg"]) * 100 for agent in baselines}
        summary["wins_vs_historical_mean"] = {agent: sum(r["avg"] > sum(x["avg"] for x in rs if x["task_id"] == r["task_id"]) / 3 for r in rows)
                                              for agent, rs in baselines.items()}
    text = ["## T2RBench 显式范围版：另一批50题", "",
            f"Sonnet每题一次、并发50，已完成{len(rows)}/50；TABLE网关与上一轮一致。产品核心、评分器和预算未改。", "",
            f"从三方都有历史结果的300题中排除原50题，在剩余{manifest['candidate_tasks']}题中按语言比例固定抽样，不按任何方案的分数筛选。种子20260927；语言分布{manifest['sample_languages']}。", "",
            f"与原50题题号重叠为0；其中{manifest['tasks_sharing_input_sources_with_development']}/50题仍共享先前任务的输入表，因此只是新问题样本，不是严格数据源隔离的留出集。", "",
            "## 同题历史对照", "", "| 方案 | 次数/题 | AVG代理分 | NAC | ICC | GEC | 完成率 | 平均时间/题 | P95 | 估算USD/题 | 总估算USD |",
            "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
    labels = {"historical_our": "历史Our", "historical_claude": "历史CC", "historical_codex": "历史Codex", "current_our": "本轮Our范围版"}
    for name, value in stats.items():
        text.append(f"| {labels[name]} | {1 if name=='current_our' else 3} | {value['avg']:.2%} | {value['nac']:.2%} | {value['icc']:.2%} | {value['gec']:.2%} | {value['completion_rate']:.2%} | {(value['latency_ms_mean'] or 0)/1000:.2f}s | {(value['latency_ms_p95'] or 0)/1000:.2f}s | ${value['mean_cost_usd_estimate']:.6f} | ${value['cost_usd']:.6f} |")
    text += ["", "历史三次、新Our一次，总额覆盖实验数不同，应优先比较单题均值。新旧平均耗时按正常完成任务计算，失败率另列。", ""]
    for name, value in stats.items():
        vals = list(value["avg_each_trial"].values())
        if len(vals) > 1:
            text.append(f"- {labels[name]}各次AVG：" + ", ".join(f"{v:.2%}" for v in vals) + f"；极差{(max(vals)-min(vals))*100:.2f}pp。")
    if summary["complete"]:
        text += ["", "## 分数差距", ""]
        for agent, delta in summary["delta_vs_historical_pp"].items():
            text.append(f"- 相对历史{agent}，AVG变化{delta:+.2f}pp；{summary['wins_vs_historical_mean'][agent]}/50题高于其历史同题均分。")
    if timing:
        text += ["", f"本批墙钟时间{timing['wall_seconds']:.2f}s，不含预检。任务级API失败尝试{summary['api_failed_attempts']}；上游状态{summary['gateway_statuses']}。"]
    text += ["", "## 限制与复现", "",
             "- 这批不按低分筛选，不能用其总分与前一批困难集直接相减来声称优化收益。只能与这50题的历史基线比较。",
             "- AVG=(NAC+ICC+GEC)/3，是参考数字召回、词汇覆盖、结构等本地代理指标，不是官方事实准确率。",
             "- 实验使用compact输出、scope_mode=declared、extended预算、外层40轮，Python单次60秒/每attempt6次；没有新增核心修复。范围声明仍是模型选择，不保证语义正确。",
             "- 模型失败保留为有效零分，不重跑到成功。历史CC/Codex非同期且不同网关，本次单次结果不能证明稳定领先。",
             "- 估算成本=(输入*3+输出*15+缓存读*0.30+缓存写*3.75)/1e6 USD。不是平台实付；网关cost缺失记null，不当作免费。预检单独记录。",
             "- 固定题号、源数据/代码/历史输出哈希以及原始报告、执行记录保存于本目录；没有上传数据集或凭证。", ""]
    (output / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    (output / "report.md").write_text("\n".join(text), encoding="utf-8")
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--previous", type=Path, default=REPO / "runs/t2r-scope50-sonnet-20260927")
    parser.add_argument("--source", type=Path, default=REPO / "runs/analysis-rescore-v2-20260921-final")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--env-file", type=Path, default=REPO.parent / ".table_api_env")
    parser.add_argument("--run", action="store_true")
    args = parser.parse_args(); args.output = args.output.resolve()
    manifest = prepare(args.previous, args.source, args.output)
    summarize(args.output, manifest)
    if not args.run:
        print(json.dumps({"prepared": True, "pool": manifest["candidate_tasks"], "languages": manifest["sample_languages"], "shared_sources": manifest["tasks_sharing_input_sources_with_development"]})); return
    if (args.output / "timing.json").exists():
        raise ValueError("already started, do not repeat paid trials")
    if subprocess.check_output(["git", "status", "--porcelain", "--untracked-files=no"], cwd=REPO, text=True):
        raise ValueError("commit code before frozen run")
    configure_gateway(args.output, args.env_file, require_same_base=True)
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=REPO, text=True).strip()
    (args.output / "launch.json").write_text(json.dumps({"code_commit": commit, "product_baseline": "d43bd3b", "new_tasks_only": True}, indent=2))
    subprocess.run(["git", "archive", "--format=tar.gz", f"--output={args.output/'evaluated-code.tar.gz'}", commit,
                    "src/tableflow/analysis", "src/tableflow/core", "packages/tableflow-bench"], cwd=REPO, check=True)
    os.environ.update({"INSIGHT_EXECUTION_BACKEND": "local", "INSIGHT_EXECUTION_BUDGET": "extended",
                       "INSIGHT_EFFICIENCY_MODE": "compact", "INSIGHT_SCOPE_MODE": "declared", "TABLE_ANALYSIS_MAX_TURNS": "40"})
    os.environ.pop("INSIGHT_QUALITY_MODE", None); os.environ.pop("TABLE_PRICE_JSON", None)
    start = time.monotonic()
    timing = {"started_utc": datetime.now(timezone.utc).isoformat(), "wall_seconds": 0, "finished": False}
    (args.output / "timing.json").write_text(json.dumps(timing))
    try:
        with gateway_accounting(args.output / "gateway_usage.jsonl"):
            run(argparse.Namespace(agent="our", benchmark="t2rbench", model=MODEL,
                data_root=str(REPO / "packages/tableflow-bench/analysis/data/raw"), output_root=str(args.output / "analysis"),
                sample_size=manifest["runnable_release_count"], task_ids_from_sample=str(args.output / "selected_tasks.jsonl"),
                seed=manifest["seed"], concurrency=50, trials=1, max_api_attempts=3, resume=False))
        timing["finished"] = True
    finally:
        timing.update(wall_seconds=time.monotonic()-start, ended_utc=datetime.now(timezone.utc).isoformat())
        (args.output / "timing.json").write_text(json.dumps(timing, indent=2))
        summary = summarize(args.output, manifest)
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
