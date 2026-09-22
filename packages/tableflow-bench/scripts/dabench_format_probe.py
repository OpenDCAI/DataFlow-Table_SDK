"""Two frozen 50-task cohorts for answer-contract and scorer normalization tests."""

from __future__ import annotations

import argparse
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import subprocess
import threading
import time
import types

import requests

from dabench_execution_probe import MODEL, REPO, choose_gateway, select_errors
from tableflow_bench.analysis.common import DEFAULT_PRICES, load_jsonl, write_jsonl
from tableflow_bench.analysis.evaluation import EVALUATION_PROTOCOL, score_outcome
from tableflow_bench.analysis.preflight import load_dabench
from tableflow_bench.analysis.runner import run
from tableflow_bench.analysis.scorer import SCORING_VERSION, aggregate


LEGACY_COMMIT = "595f683"
LEGACY_PATH = "packages/tableflow-bench/analysis/src/analysis/scorer.py"


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def legacy_scorer():
    code = subprocess.check_output(["git", "show", f"{LEGACY_COMMIT}:{LEGACY_PATH}"], cwd=REPO)
    module = types.ModuleType("frozen_v2_scorer")
    exec(compile(code, f"{LEGACY_COMMIT}:{LEGACY_PATH}", "exec"), module.__dict__)
    return module, hashlib.sha256(code).hexdigest()


def rescore(rows, tasks):
    return [{**row, "source_scoring_version": row.get("scoring_version"), "source_exact_match": row.get("exact_match"),
             **score_outcome("dabench", row["prediction"], tasks[str(row["task_id"])], row.get("failure_type"))}
            for row in rows]


def prepare(source, previous, output):
    tasks = {str(t["id"]): t for t in load_dabench(REPO / "packages/tableflow-bench/analysis/data/raw/DABench")}
    old_ids = [str(r["id"]) for r in load_jsonl(previous / "selected_tasks.jsonl")]
    if len(old_ids) != 50 or len(set(old_ids)) != 50:
        raise ValueError("previous cohort must contain 50 unique task IDs")
    files = {agent: source / "analysis/dabench" / agent / MODEL / "results.jsonl" for agent in ("our", "claude", "codex")}
    all_rows = {agent: rescore(load_jsonl(path), tasks) for agent, path in files.items()}
    new_ids, eligible = select_errors([r for r in all_rows["our"] if str(r["task_id"]) not in old_ids], 50, 20260923)
    previous_file = previous / "analysis/dabench/our" / MODEL / "results.jsonl"
    previous_rows = rescore(load_jsonl(previous_file), tasks)
    if len(previous_rows) != 50 or {str(r["task_id"]) for r in previous_rows} != set(old_ids):
        raise ValueError("previous run is incomplete")
    _, legacy_hash = legacy_scorer()
    cohorts = {"repeat50": old_ids, "holdout50": new_ids}
    manifest = {
        "cohorts": cohorts, "eligible_holdout_tasks": eligible, "holdout_seed": 20260923,
        "model": MODEL, "trials": 1, "concurrency": 50, "scoring_version": SCORING_VERSION,
        "evaluation_protocol": EVALUATION_PROTOCOL,
        "selection": "repeat50 unchanged; holdout50 excludes repeat50 and is sampled from all-three-wrong valid historical Our trials under v3",
        "source": str(source.resolve()), "previous_run": str(previous.resolve()),
        "source_hashes": {agent: digest(path) for agent, path in files.items()},
        "previous_results_sha256": digest(previous_file), "legacy_scorer_sha256": legacy_hash,
        "scorer_sha256": digest(REPO / LEGACY_PATH),
        "answer_prompt_sha256": digest(REPO / "src/tableflow/analysis/prompts/system_prompts.py"),
        "price_usd_per_million": DEFAULT_PRICES[MODEL],
        "changes": ["generic user-format priority in SDK prompt and answer schema", "symmetric literal normalization and explicit-field extraction in v3 scorer"],
        "unchanged": ["local Python tool", "route and evidence budgets", "execution call/time budgets", "SDK backend", "model label"],
    }
    path = output / "experiment_manifest.json"
    if path.exists():
        if json.loads(path.read_text()) != manifest:
            raise ValueError("frozen experiment changed; use a new output directory")
        for name, ids in cohorts.items():
            if load_jsonl(output / name / "selected_tasks.jsonl") != [{"id": task_id} for task_id in ids]:
                raise ValueError("frozen task sample changed")
        return manifest, tasks
    output.mkdir(parents=True, exist_ok=False)
    for name, ids in cohorts.items():
        folder = output / name
        folder.mkdir()
        write_jsonl(folder / "selected_tasks.jsonl", [{"id": task_id} for task_id in ids])
        for agent, rows in all_rows.items():
            subset = [r for r in rows if str(r["task_id"]) in ids]
            pairs = {(str(r["task_id"]), r["trial_index"]) for r in subset}
            if len(subset) != 150 or pairs != {(task_id, trial) for task_id in ids for trial in (1, 2, 3)}:
                raise ValueError(f"incomplete baseline {name}/{agent}")
            if any(r.get("valid_trial") is False or r["score_status"] != "scored" for r in subset):
                raise ValueError(f"invalid/unscorable baseline {name}/{agent}")
            write_jsonl(folder / f"historical_{agent}_v3.jsonl", subset)
        if name == "repeat50":
            write_jsonl(folder / "previous_our_v3.jsonl", previous_rows)
    path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    # Preserve the earlier gateway to avoid confounding the format comparison.
    gateway = previous / "gateway_manifest.json"
    if gateway.exists():
        (output / "gateway_manifest.json").write_bytes(gateway.read_bytes())
    return manifest, tasks


@contextmanager
def gateway_accounting(path):
    """Observe only selected upstream usage; never persist prompts or credentials."""
    original = requests.post
    target = os.environ["TABLEFLOW_PROXY_OPENAI_API_BASE"].rstrip("/") + "/chat/completions"
    lock = threading.Lock()

    def post(url, *args, **kwargs):
        if url != target:
            return original(url, *args, **kwargs)
        start = time.monotonic()
        row = {"started_utc": datetime.now(timezone.utc).isoformat()}
        try:
            response = original(url, *args, **kwargs)
            row["status"] = response.status_code
            if response.status_code == 200:
                data = response.json()
                usage = data.get("usage") or {}
                row.update(model=data.get("model"), usage={k: usage[k] for k in (
                    "prompt_tokens", "completion_tokens", "total_tokens", "cost", "cost_usd",
                    "input_tokens", "output_tokens", "prompt_tokens_details", "completion_tokens_details",
                    "cache_read_input_tokens", "cache_creation_input_tokens",
                ) if k in usage})
            return response
        except Exception as exc:
            row["error_type"] = type(exc).__name__
            raise
        finally:
            row["duration_ms"] = int((time.monotonic() - start) * 1000)
            with lock, path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(row, ensure_ascii=False) + "\n")

    requests.post = post
    try:
        yield
    finally:
        requests.post = original


def metrics(rows, legacy, tasks):
    stats = aggregate(rows)
    stats["valid_trials"] = len(rows)
    stats["mean_cost_usd_estimate"] = stats["cost_usd"] / len(rows) if rows else None
    stats["format_extracted_trials"] = sum(r.get("extraction_method") != "bare_value" and not r.get("missing_answers")
                                          and not r.get("conflicting_answers") and not r.get("malformed_answer") for r in rows)
    legacy_scores = [legacy.score_dabench(r["prediction"], tasks[str(r["task_id"])] ["label"])["exact_match"]
                     if not r.get("failure_type") else 0 for r in rows]
    stats["v2_accuracy_same_generations"] = sum(legacy_scores) / len(legacy_scores) if legacy_scores else None
    stats["accuracy_each_trial"] = {str(t): aggregate([r for r in rows if r["trial_index"] == t])["accuracy"]
                                    for t in sorted({r["trial_index"] for r in rows})}
    return stats


def summarize(output, manifest, tasks):
    legacy, _ = legacy_scorer()
    summary = {"scoring_version": SCORING_VERSION, "cohorts": {}}
    text = ["## DABench 答案格式优化评测", "", "模型：claude-sonnet-5。每批 50 题、每题 1 次、并发 50；两批不重叠，顺序运行。",
            "", "所有历史对照和新输出统一使用 v3 评分；同时保留同一输出的 v2 分数，区分评分修复与新生成收益。", ""]
    gateway = output / "gateway_manifest.json"
    if gateway.exists():
        summary["gateway"] = json.loads(gateway.read_text())
        text += [f"网关：{summary['gateway']['gateway']}；请求模型名：`{summary['gateway']['wire_model']}`。", ""]
    for name, ids in manifest["cohorts"].items():
        folder = output / name
        source_rows = {f"historical_{agent}": load_jsonl(folder / f"historical_{agent}_v3.jsonl") for agent in ("our", "claude", "codex")}
        if name == "repeat50":
            source_rows["previous_python"] = load_jsonl(folder / "previous_our_v3.jsonl")
        run_root = folder / "analysis/dabench/our" / MODEL
        fresh = load_jsonl(run_root / "results.jsonl")
        if fresh:
            pairs = {(str(r["task_id"]), r["trial_index"]) for r in fresh}
            if len(pairs) != len(fresh) or any(task_id not in ids or trial != 1 for task_id, trial in pairs):
                raise ValueError("unexpected/duplicate new trials")
            source_rows["optimized_our"] = fresh
        data = {label: metrics(rows, legacy, tasks) for label, rows in source_rows.items()}
        attempts = load_jsonl(run_root / "attempts.jsonl")
        usage = load_jsonl(folder / "gateway_usage.jsonl")
        usage_cost = [r["usage"]["cost"] for r in usage if isinstance((r.get("usage") or {}).get("cost"), (float, int))]
        timing = json.loads((folder / "timing.json").read_text()) if (folder / "timing.json").exists() else None
        cohort = {"complete": len(fresh) == 50, "results": data, "timing": timing,
                  "api_failure_attempts": sum(bool(r.get("api_failure")) for r in attempts),
                  "all_attempts_cost_usd_estimate": sum(float(r.get("cost_usd") or 0) for r in attempts),
                  "gateway_requests": len(usage), "gateway_reported_cost_raw": sum(usage_cost) if usage_cost else None,
                  "gateway_cost_units": "unverified; do not label USD or treat as a billing receipt"}
        manifests = list(run_root.glob("artifacts/**/executions/**/manifest.json"))
        outcomes = [json.loads(p.read_text()) for p in run_root.glob("artifacts/**/executions/**/outcome.json")]
        cohort["execution"] = {"calls": len(manifests), "successes": sum(r.get("ok") is True for r in outcomes),
                               "errors": dict(Counter((r.get("error") or {}).get("type") for r in outcomes if not r.get("ok")))}
        if cohort["complete"]:
            cohort["exceeds_historical_mean"] = {a: data["optimized_our"]["accuracy"] > data[f"historical_{a}"]["accuracy"] for a in ("claude", "codex")}
        summary["cohorts"][name] = cohort
        text += [f"## {'原 50 条复测' if name == 'repeat50' else '另外 50 条历史错题'}", "",
                 "| 方案 | 有效次数 | v3 准确率 | 同输出 v2 分数 | 字段准确率 | 平均耗时/题 | P95/题 | 平均 cost/题（估算 USD） | 总 cost（估算 USD） |",
                 "|---|---:|---:|---:|---:|---:|---:|---:|---:|"]
        labels = {"historical_our": "历史 Our", "historical_claude": "历史 CC", "historical_codex": "历史 Codex",
                  "previous_python": "上轮 Our（已开放 Python）", "optimized_our": "本轮 Our（格式优化）"}
        for label, m in data.items():
            text.append(f"| {labels[label]} | {m['valid_trials']} | {m['accuracy']:.2%} | {m['v2_accuracy_same_generations']:.2%} | {m['answer_accuracy']:.2%} | {(m['latency_ms_mean'] or 0)/1000:.2f}s | {(m['latency_ms_p95'] or 0)/1000:.2f}s | ${m['mean_cost_usd_estimate']:.6f} | ${m['cost_usd']:.6f} |")
        text += ["", "历史方案各有 3 次/题，新评测及上轮 Python 评测各有 1 次/题；总 cost 不可直接比较，优先比较每题均值。", ""]
        for label, m in data.items():
            if len(m["accuracy_each_trial"]) > 1:
                values = list(m["accuracy_each_trial"].values())
                text.append(f"- {labels[label]}：各次准确率 " + ", ".join(f"{v:.2%}" for v in values) + f"；极差 {(max(values)-min(values))*100:.2f} 个百分点。")
        if timing:
            text += ["", f"本批墙钟耗时：{timing['wall_seconds']:.2f}s；不含预检。"]
        if fresh:
            text += ["", f"答案字段提取完整：{data['optimized_our']['format_extracted_trials']}/{len(fresh)}；API 失败尝试：{cohort['api_failure_attempts']}。",
                     f"Python 调用 {len(manifests)} 次，其中 {cohort['execution']['successes']} 次返回成功。"]
        if usage_cost:
            text += ["", f"网关 usage.cost 原始累计值：{sum(usage_cost):.8f}（{len(usage_cost)}/{len(usage)} 个请求有值）；币种和计价语义未验证，不作为美元账单。"]
        if not cohort["complete"]:
            text += ["", f"状态：{len(fresh)}/50，尚未完成；不对未完成结果作胜负结论。"]
        elif name == "repeat50":
            gain = data["optimized_our"]["accuracy"] - data["previous_python"]["accuracy"]
            text += ["", f"同一 v3 口径下，相比上轮已开放 Python 的输出，本次新生成变化：{gain*100:+.2f} 个百分点。"]
        text += [""]
    text += ["## 计算方式与限制", "",
             "- 准确率为完整答对的任务比例；字段准确率为每题正确字段比例的均值。v3 只解析明确字段和结构化字面量，不从解释里搜正确数字。",
             "- v3 对预测与标签对称处理引号、字典和数组；保持列表顺序、单位和数值差异，拒绝重复冲突答案。评分规则对 Our、CC、Codex 一致。",
             "- 原 50 条只用于修复开发；第二批是在新评分下仍三次均错的历史 Our 任务中抽取，排除原 50 条且不参考 CC/Codex 得分。两批均是困难子集，不代表 DABench 全量准确率。",
             "- 对比历史结果存在时间、网关、其他 SDK 修复等混杂；新旧网关同模型名不证明实际后端完全相同。当前实验无三次稳定性估计。",
             "- 耗时是端到端单题时间；另列批次墙钟时间。历史并发配置可能不同，耗时差异不能全归因于格式优化。",
             "- 标准化 cost = (input_tokens*3 + output_tokens*15 + cache_read_tokens*0.30 + cache_write_tokens*3.75)/1e6 USD，使用固定比较费率，不声称是当前网关实际扣款。预检使用量独立保存。",
             "- 报告中的历史和当前 token 统计依赖各 SDK/网关 usage 口径；可能存在差异。表格总 cost 包含有效实验，API 失败尝试的成本另存 comparison.json。",
             "- 原始预测、评分版本、代码哈希、固定样本和请求 usage 均保留，不上传数据集或凭证。", ""]
    (output / "comparison.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    (output / "report.md").write_text("\n".join(text), encoding="utf-8")
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=REPO / "runs/analysis-rescore-v2-20260921-final")
    parser.add_argument("--previous", type=Path, default=REPO / "runs/dabench-local-exec-50-sonnet-20260922")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--run", action="store_true")
    args = parser.parse_args()
    args.output = args.output.resolve()
    manifest, tasks = prepare(args.source, args.previous, args.output)
    summarize(args.output, manifest, tasks)
    if not args.run:
        print(json.dumps({"cohorts": {k: len(v) for k, v in manifest['cohorts'].items()}, "eligible_holdout": manifest['eligible_holdout_tasks']}))
        return
    if any((args.output / name / "timing.json").exists() for name in manifest["cohorts"]):
        raise ValueError("run already started; do not silently rerun paid trials")
    choose_gateway(args.output)
    os.environ.update({"INSIGHT_EXECUTION_BACKEND": "local", "TABLE_ANALYSIS_MAX_TURNS": "26"})
    os.environ.pop("TABLE_PRICE_JSON", None)
    files = subprocess.check_output(["git", "ls-files", "src/tableflow/analysis", "packages/tableflow-bench"], cwd=REPO, text=True).splitlines()
    code = {p: digest(REPO / p) for p in files if p.endswith(".py")}
    code[str(Path(__file__).relative_to(REPO))] = digest(__file__)
    (args.output / "code_manifest.json").write_text(json.dumps(code, indent=2), encoding="utf-8")
    for name in manifest["cohorts"]:
        folder = args.output / name
        started = time.monotonic()
        timing = {"started_utc": datetime.now(timezone.utc).isoformat(), "wall_seconds": 0, "finished": False}
        (folder / "timing.json").write_text(json.dumps(timing))
        print(json.dumps({"cohort": name, "status": "starting", "tasks": 50, "concurrency": 50}), flush=True)
        try:
            with gateway_accounting(folder / "gateway_usage.jsonl"):
                run(argparse.Namespace(agent="our", benchmark="dabench", model=MODEL,
                                       data_root=str(REPO / "packages/tableflow-bench/analysis/data/raw"),
                                       output_root=str(folder / "analysis"), sample_size=None,
                                       task_ids_from_sample=str(folder / "selected_tasks.jsonl"), seed=20260923,
                                       concurrency=50, trials=1, max_api_attempts=3, resume=False))
            timing["finished"] = True
        finally:
            timing.update(wall_seconds=time.monotonic() - started, ended_utc=datetime.now(timezone.utc).isoformat())
            (folder / "timing.json").write_text(json.dumps(timing, indent=2))
            result = summarize(args.output, manifest, tasks)
        print(json.dumps({"cohort": name, "status": "finished", "summary": result["cohorts"][name]}, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
