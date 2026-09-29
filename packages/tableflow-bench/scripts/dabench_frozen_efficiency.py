"""Evaluate exact compact commit 5e62d55 on the full DABench release."""

import argparse
from collections import Counter
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import types


REPO = Path(__file__).resolve().parents[3]
COMMIT = "5e62d55ccd5852d66afc1d96ec3b2da88ff5a609"
MODEL = "claude-sonnet-5"


def digest(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def bootstrap(frozen, *, expected_commit=COMMIT, config_kwargs=None,
              forbidden_fields=("scope_mode", "quality_mode")):
    """Override editable-install mappings without changing the shared environment."""
    frozen = frozen.resolve()
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=frozen, text=True).strip()
    dirty = subprocess.check_output(["git", "status", "--porcelain", "--untracked-files=no"], cwd=frozen, text=True)
    if head != expected_commit or dirty:
        raise ValueError(f"frozen worktree must be clean and at exactly {expected_commit}")
    if any(name == "tableflow" or name.startswith("tableflow.") or name == "tableflow_bench.analysis"
           or name.startswith("tableflow_bench.analysis.") for name in sys.modules):
        raise ValueError("bootstrap must happen before SDK/benchmark imports")
    sys.path.insert(0, str(frozen / "src"))
    sys.path.insert(0, str(frozen / "packages/tableflow-bench/scripts"))
    package = types.ModuleType("tableflow_bench")
    package.__path__ = []
    sys.modules["tableflow_bench"] = package
    path = frozen / "packages/tableflow-bench/analysis/src/analysis"
    spec = importlib.util.spec_from_file_location("tableflow_bench.analysis", path / "__init__.py", submodule_search_locations=[str(path)])
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    package.analysis = module
    spec.loader.exec_module(module)
    import tableflow
    from tableflow_bench.analysis import runner
    from tableflow.analysis.config import RunConfig
    if not Path(tableflow.__file__).resolve().is_relative_to(frozen) or not Path(runner.__file__).resolve().is_relative_to(frozen):
        raise ValueError("SDK or runner imported outside the frozen worktree")
    cfg = RunConfig(**(config_kwargs if config_kwargs is not None else {
        "efficiency_mode": "compact", "execution_budget": "extended", "execution_backend": "local"}))
    if any(hasattr(cfg, name) for name in forbidden_fields):
        raise ValueError("newer quality/scope configuration leaked into frozen runtime")
    return {"tableflow": str(Path(tableflow.__file__).resolve()), "runner": str(Path(runner.__file__).resolve()),
            "commit": head, "config": {"efficiency_mode": getattr(cfg, "efficiency_mode", "not_implemented"),
                                       "execution_budget": getattr(cfg, "execution_budget", "original_route_limits"),
                                       "execution_backend": cfg.effective_execution_backend,
                                       "python_max_calls": getattr(cfg, "execution_max_calls", cfg.sandbox_max_calls)}}


def strict_rows(path):
    return [json.loads(line) for line in Path(path).read_text().splitlines() if line.strip()]


def validate_pairs(rows, task_ids, trials):
    expected = {(str(t), i) for t in task_ids for i in trials}
    actual = {(str(r["task_id"]), r["trial_index"]) for r in rows}
    if actual != expected or len(actual) != len(rows) or any(r.get("valid_trial") is False for r in rows):
        raise ValueError("invalid, duplicate or missing trials")


def prepare(frozen, output, imported):
    from tableflow_bench.analysis.preflight import load_dabench
    from tableflow_bench.analysis.common import write_jsonl
    from tableflow_bench.analysis.evaluation import score_outcome, EVALUATION_PROTOCOL
    from tableflow_bench.analysis.scorer import SCORING_VERSION
    tasks = load_dabench(REPO / "packages/tableflow-bench/analysis/data/raw/DABench")
    task_map = {str(t["id"]): t for t in tasks}
    if len(tasks) != 257 or len(task_map) != 257:
        raise ValueError("expected the full 257-task release")
    tracked = subprocess.check_output(["git", "ls-files", "src", "packages/tableflow-bench"], cwd=frozen, text=True).splitlines()
    code_hashes = {p: digest(frozen / p) for p in tracked if p.endswith(".py")}
    baselines, source_hashes = {}, {}
    for agent in ("our", "claude", "codex"):
        folder = REPO / "runs/analysis-rescore-v2-20260921-final/analysis/dabench" / agent / MODEL
        rows = strict_rows(folder / "results.jsonl")
        sample = strict_rows(folder / "sample.jsonl")
        if {str(t["id"]): t for t in sample} != task_map:
            raise ValueError("historical release differs")
        validate_pairs(rows, task_map, (1, 2, 3))
        if any(r["model"] != MODEL for r in rows):
            raise ValueError("baseline model mismatch")
        baselines[f"historical_{agent}"] = [{**r, **score_outcome("dabench", r["prediction"], task_map[r["task_id"]], r.get("failure_type"))} for r in rows]
        for file in ("results.jsonl", "sample.jsonl"):
            source_hashes[str(folder / file)] = digest(folder / file)
    previous = REPO / "runs/dabench-full-v3-sonnet-20260922/combined_results.jsonl"
    previous_rows = strict_rows(previous)
    validate_pairs(previous_rows, task_map, (1,))
    baselines["previous_full_schema_our"] = [{**r, **score_outcome("dabench", r["prediction"], task_map[r["task_id"]], r.get("failure_type"))} for r in previous_rows]
    source_hashes[str(previous)] = digest(previous)
    source_gateway = REPO / "runs/t2r-efficiency50-sonnet-20260927/gateway_manifest.json"
    source_hashes[str(source_gateway)] = digest(source_gateway)
    manifest = {"product_commit": COMMIT, "frozen_worktree": str(frozen), "imports": imported,
                "benchmark": "dabench", "model": MODEL, "trials": 1, "concurrency": 50,
                "sample_size": 257, "selected_ids": list(task_map), "reused_valid_trials": 0,
                "reuse_reason": "No prior DABench run from the pure compact efficiency version exists; earlier generations are comparison-only",
                "efficiency_mode": "compact", "execution_budget": "extended", "execution_backend": "local", "max_turns_outer": 40,
                "scoring_version": SCORING_VERSION, "evaluation_protocol": EVALUATION_PROTOCOL,
                "code_hashes": code_hashes, "source_hashes": source_hashes, "driver_sha256": digest(__file__)}
    path = output / "experiment_manifest.json"
    if path.exists():
        if json.loads(path.read_text()) != manifest or strict_rows(output / "selected_tasks.jsonl") != tasks:
            raise ValueError("frozen configuration changed")
    else:
        output.mkdir(parents=True, exist_ok=False)
        path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        write_jsonl(output / "selected_tasks.jsonl", tasks)
        for name, rows in baselines.items():
            write_jsonl(output / f"{name}.jsonl", rows)
        (output / "previous_gateway_manifest.json").write_bytes(source_gateway.read_bytes())
    return manifest


def summarize(output, manifest):
    from tableflow_bench.analysis.scorer import aggregate
    from tableflow_bench.analysis.common import load_jsonl
    root = output / "analysis/dabench/our" / MODEL
    rows = load_jsonl(root / "results.jsonl")
    actual = {(r["task_id"], r["trial_index"]) for r in rows}
    if len(actual) != len(rows) or any(t not in manifest["selected_ids"] or i != 1 for t, i in actual):
        raise ValueError("unexpected new trials")
    complete = len(rows) == 257
    if complete:
        validate_pairs(rows, manifest["selected_ids"], (1,))
    sources = {name: strict_rows(output / f"{name}.jsonl") for name in
               ("historical_our", "historical_claude", "historical_codex", "previous_full_schema_our")}
    if rows:
        sources["pure_efficiency_our"] = rows
    metrics = {}
    for name, rs in sources.items():
        a = aggregate(rs)
        a.update(correct_trials=sum(r.get("exact_match") == 1 for r in rs), cost_usd_per_trial=a["cost_usd"] / len(rs),
                 completion_rate=a["completed"] / len(rs),
                 accuracy_each_trial={str(i): aggregate([r for r in rs if r["trial_index"] == i])["accuracy"] for i in sorted({r["trial_index"] for r in rs})})
        metrics[name] = a
    usage = load_jsonl(output / "gateway_usage.jsonl")
    attempts = load_jsonl(root / "attempts.jsonl")
    timing = json.loads((output / "timing.json").read_text()) if (output / "timing.json").exists() else None
    modes, end_status = Counter(), Counter()
    for path in root.glob("artifacts/trial-1/sdk_runs/*/result.json"):
        art = json.loads(path.read_text()).get("_meta", {}).get("artifacts", {})
        cfg = art.get("runtime_config") or {}
        modes[f"{cfg.get('efficiency_mode')}/{cfg.get('execution_budget')}/{(cfg.get('sandbox') or {}).get('backend')}"] += 1
        end_status[(art.get("result_status") or {}).get("subtype", "missing")] += 1
    summary = {"complete": complete, "valid_trials": len(rows), "expected_trials": 257, "product_commit": COMMIT,
               "results": metrics, "timing": timing, "runtime_modes": dict(modes), "result_statuses": dict(end_status),
               "api_failed_attempts": sum(bool(r.get("api_failure")) for r in attempts),
               "all_attempts_estimated_cost_usd": sum(r.get("cost_usd", 0) for r in attempts),
               "gateway_requests": len(usage), "gateway_statuses": dict(Counter(str(r.get("status") or r.get("error_type")) for r in usage)),
               "gateway_reported_cost_raw": None, "unscorable_task_ids": sorted({r['task_id'] for r in rows if r.get('score_status')=='unscorable_label'})}
    raw_costs = [(r.get("usage") or {}).get("cost") for r in usage]
    known_costs = [v for v in raw_costs if isinstance(v, (float, int))]
    if known_costs:
        summary["gateway_reported_cost_raw"] = sum(known_costs)
    summary["gateway_cost_units"] = "unverified; not a platform bill"
    if complete:
        cur = metrics['pure_efficiency_our']
        summary['delta_vs_baselines'] = {name: {'accuracy_pp': (cur['accuracy']-v['accuracy'])*100,
                                               'mean_cost_pct': (cur['cost_usd_per_trial']/v['cost_usd_per_trial']-1)*100,
                                               'mean_latency_pct': (cur['latency_ms_mean']/v['latency_ms_mean']-1)*100}
                                          for name,v in metrics.items() if name!='pure_efficiency_our'}
    text = ["## DABench 单纯效率版全量评测", "",
            f"冻结产品提交 `{COMMIT[:7]}`，Sonnet每题1次、并发50，完成{len(rows)}/257。未混入范围工具、效果检查或后续提示改动。", "",
            "未找到同版本DABench旧结果可复用，因此本次运行全部257题。之前85.94%是较早的完整输出格式优化版，作为对照而非本次复用数据。", "",
            "## 同题对照", "", "| 方案 | 实验数 | 可评分数 | 严格准确率 | 字段准确率 | 完成率 | 平均时间/题 | P95/题 | 估算USD/题 | 估算总USD |",
            "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
    labels = {'historical_our':'历史Our','historical_claude':'历史CC','historical_codex':'历史Codex',
              'previous_full_schema_our':'先前代码执行＋格式优化版','pure_efficiency_our':'单纯效率版5e62d55'}
    for name, m in metrics.items():
        text.append(f"| {labels[name]} | {m['tasks']} | {m['scorable_trials']} | {m['accuracy']:.2%} | {m['answer_accuracy']:.2%} | {m['completion_rate']:.2%} | {(m['latency_ms_mean'] or 0)/1000:.2f}s | {(m['latency_ms_p95'] or 0)/1000:.2f}s | ${m['cost_usd_per_trial']:.6f} | ${m['cost_usd']:.6f} |")
    text += ["", "历史三方每题3次、771次实验；两个改进版各每题1次、257次。总额不能直接比较，应看单题成本。", ""]
    for name,m in metrics.items():
        values = list(m['accuracy_each_trial'].values())
        if len(values)>1:
            text.append(f"- {labels[name]}各次准确率："+', '.join(f'{v:.2%}' for v in values)+f"；极差{(max(values)-min(values))*100:.2f}pp。")
    if timing:
        text += ["",f"批次墙钟时间{timing['wall_seconds']:.2f}s，不含预检。任务级API失败尝试{summary['api_failed_attempts']}；请求状态{summary['gateway_statuses']}。"]
    text += ["", "## 口径与限制", "",
             "- 全257题均运行；题734重复gold字段无分组标识，对所有方案统一排除准确率分母，保留运行时间和成本。因此一次完整结果有256题可评分。",
             "- 所有对照都使用冻结工作区的v3评分器；预测内容不改写，模型有效失败计零分，不重跑到正确。",
             "- compact效率模式保留Python和用户格式优先规则，只压缩模型输出/提示。使用extended预算、外层40轮、Python每attempt6次；这不是早期DABench的balanced配置。",
             "- 新实验使用TABLE，先前85.94%来自ONEAPI，历史CLI非同期且也不同网关；分数和成本变化不是纯schema单因素消融。",
             "- 估算USD=(input*3+output*15+cache_read*0.30+cache_write*3.75)/1e6，固定费率而非实际扣款；网关缺失cost记null，不等于免费。",
             "- 平均时延按正常完成任务计算，失败率另列；请求级重试开销见gateway_usage.jsonl。预检用量单独保存。",
             "- 此前部分DABench任务用于优化开发，且当前仅一次，不证明未见数据上的稳定领先。", ""]
    if not complete:
        text.append("尚未完成，不将部分新结果当作全量结论。")
    (output / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    (output / "report.md").write_text("\n".join(text)+'\n', encoding="utf-8")
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--frozen-root',type=Path,default=REPO.parent/'DataFlow-Table_SDK-efficiency-frozen-5e62d55')
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--env-file',type=Path,default=REPO.parent/'.table_api_env')
    parser.add_argument('--run',action='store_true')
    parser.add_argument('--resume',action='store_true')
    args=parser.parse_args(); args.output=args.output.resolve();args.frozen_root=args.frozen_root.resolve()
    imported=bootstrap(args.frozen_root)
    manifest=prepare(args.frozen_root,args.output,imported)
    summarize(args.output,manifest)
    print(json.dumps({'imports':imported,'tasks':257,'reusable_trials':0}),flush=True)
    if not args.run:return
    if (args.output/'timing.json').exists() and not args.resume:raise ValueError('already launched; use --resume for missing valid trials only')
    if json.loads((args.output/'summary.json').read_text())['complete']:raise ValueError('all trials already complete; no duplicate model calls')
    from dotenv import dotenv_values
    from tableflow_bench.analysis.preflight import api_config_from_env
    from dabench_execution_probe import preflight
    from dabench_format_probe import gateway_accounting
    values=dotenv_values(args.env_file,interpolate=False)
    for key in ('TABLE_API_URL','TABLE_API_KEY'):
        value=(values.get(key) or '').strip()
        if not value:raise ValueError(f'missing {key}')
        os.environ[key]=value
    api=api_config_from_env()
    prior=json.loads((args.output/'previous_gateway_manifest.json').read_text())
    identity={'gateway':'table','url_env':'TABLE_API_URL','key_env':'TABLE_API_KEY','wire_model':MODEL,
              'base_url_sha256':hashlib.sha256(api.openai_base_url.encode()).hexdigest()}
    if identity['base_url_sha256']!=prior['base_url_sha256']:raise ValueError('endpoint differs from original efficiency run')
    readiness=preflight(api,MODEL)
    (args.output/'api_preflight.json').write_text(json.dumps(readiness,indent=2))
    if not readiness['ready']:raise RuntimeError('gateway preflight failed; no batch launched')
    (args.output/'gateway_manifest.json').write_text(json.dumps(identity,indent=2))
    os.environ.update({'TABLEFLOW_PROXY_OPENAI_API_BASE':api.openai_base_url,'TABLEFLOW_PROXY_OPENAI_API_KEY':api.key,
                       'OPENAI_TARGET_MODEL':MODEL,'INSIGHT_EXECUTION_BACKEND':'local','INSIGHT_EXECUTION_BUDGET':'extended',
                       'INSIGHT_EFFICIENCY_MODE':'compact','TABLE_ANALYSIS_MAX_TURNS':'40'})
    for key in ('INSIGHT_SCOPE_MODE','INSIGHT_QUALITY_MODE','TABLE_PRICE_JSON'):os.environ.pop(key,None)
    if not (args.output/'evaluated-code.tar.gz').exists():
        subprocess.run(['git','archive','--format=tar.gz',f"--output={args.output/'evaluated-code.tar.gz'}",COMMIT,
                        'src','packages/tableflow-bench'],cwd=args.frozen_root,check=True)
    start=time.monotonic();timing={'started_utc':datetime.now(timezone.utc).isoformat(),'finished':False,'wall_seconds':0}
    if args.resume:
        timing['previous_segments']=json.loads((args.output/'timing.json').read_text())
    (args.output/'timing.json').write_text(json.dumps(timing))
    from tableflow_bench.analysis.runner import run
    try:
        with gateway_accounting(args.output/'gateway_usage.jsonl'):
            run(argparse.Namespace(agent='our',benchmark='dabench',model=MODEL,
                data_root=str(REPO/'packages/tableflow-bench/analysis/data/raw'),output_root=str(args.output/'analysis'),
                sample_size=None,task_ids_from_sample=str(args.output/'selected_tasks.jsonl'),seed=20260929,
                concurrency=50,trials=1,max_api_attempts=3,resume=args.resume))
        timing['finished']=True
    finally:
        timing.update(wall_seconds=time.monotonic()-start,ended_utc=datetime.now(timezone.utc).isoformat())
        (args.output/'timing.json').write_text(json.dumps(timing,indent=2))
        summary=summarize(args.output,manifest)
    print(json.dumps(summary,ensure_ascii=False,indent=2))


if __name__=='__main__':main()
