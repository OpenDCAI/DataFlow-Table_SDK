"""Same30 T2R pilot for Terra/DeepSeek on the frozen compact Analysis build."""

import argparse
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import subprocess
import time
import urllib.error
import urllib.request

from dabench_frozen_efficiency import COMMIT, REPO, bootstrap, digest, strict_rows, validate_pairs


MODELS = ("gpt-5.6-terra", "deepseek-v4-flash")
SEED = 20261012


def prepare(frozen, output):
    from tableflow_bench.analysis.preflight import load_t2rbench, stratified_t2r
    from tableflow_bench.analysis.runner import _task_id, _task_sources
    from tableflow_bench.analysis.evaluation import score_outcome, REPORT_SERIALIZER
    from tableflow_bench.analysis.common import write_jsonl
    from tableflow_bench.analysis.scorer import SCORING_VERSION

    raw = REPO / "packages/tableflow-bench/analysis/data/raw"
    release = {_task_id(t, "t2rbench"): t for t in load_t2rbench(raw / "TeleTableBench")}
    histories, hashes, shared = {}, {}, None
    for model in MODELS:
        for agent in ("our", "claude", "codex"):
            folder = REPO / "runs/analysis-rescore-v2-20260921-final/analysis/t2rbench" / agent / model
            samples = {_task_id(t, "t2rbench"): t for t in strict_rows(folder / "sample.jsonl")}
            if len(samples) != 300 or any(release.get(k) != t for k, t in samples.items()):
                raise ValueError("historical task definitions differ")
            if shared is None:
                shared = samples
            elif shared != samples:
                raise ValueError("models/agents do not have the same historical300 sample")
            rows = strict_rows(folder / "results.jsonl")
            validate_pairs(rows, samples, (1, 2, 3))
            if any(r.get("model") != model for r in rows):
                raise ValueError("historical model mismatch")
            if agent == "our" and any(r.get("output_serializer") != REPORT_SERIALIZER for r in rows):
                raise ValueError("historical generated-report serializer mismatch")
            histories[model, agent] = rows
            for name in ("sample.jsonl", "results.jsonl"):
                hashes[str(folder / name)] = digest(folder / name)
    selected = stratified_t2r(list(shared.values()), 30, SEED)
    ids = [_task_id(t, "t2rbench") for t in selected]
    inputs = {p for task in selected for p in _task_sources(raw, task)[1]}
    if any(not _task_sources(raw, task)[1] for task in selected):
        raise ValueError("selected task inputs missing")
    paths = subprocess.check_output(["git", "ls-files", "src", "packages/tableflow-bench"], cwd=frozen, text=True).splitlines()
    manifest = {
        "benchmark": "t2rbench", "models": list(MODELS), "product_commit": COMMIT,
        "frozen_worktree": str(frozen), "selected_ids": ids, "sample_size": 30,
        "seed": SEED, "selection": "language-proportional deterministic sample from common300, no score filter",
        "languages": dict(Counter(t["language"] for t in selected)), "trials": 1,
        "concurrency": 30, "efficiency_mode": "compact", "execution_budget": "extended",
        "execution_backend": "local", "max_turns_outer": 40, "scoring_version": SCORING_VERSION,
        "source_hashes": hashes, "input_hashes": {str(p): digest(p) for p in sorted(inputs)},
        "product_hashes": {p: digest(frozen / p) for p in paths if p.endswith(".py")},
        "driver_sha256": digest(__file__),
        "runnable_release_count": sum(bool(_task_sources(raw, t)[1]) for t in release.values()),
    }
    path = output / "experiment_manifest.json"
    if path.exists():
        if json.loads(path.read_text()) != manifest or strict_rows(output / "sample30.jsonl") != selected:
            raise ValueError("frozen sample or code changed")
    else:
        output.mkdir(parents=True, exist_ok=False)
        path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        write_jsonl(output / "sample30.jsonl", selected)
        for (model, agent), rows in histories.items():
            subset = [r for r in rows if r["task_id"] in ids]
            validate_pairs(subset, ids, (1, 2, 3))
            scored = [{**r, **score_outcome("t2rbench", r["prediction"], release[r["task_id"]], r.get("failure_type"))}
                      for r in subset]
            write_jsonl(output / model / f"historical_{agent}.jsonl", scored)
    return manifest


def preflight(model, env_file):
    from dotenv import dotenv_values
    from tableflow_bench.analysis.preflight import api_config_from_env
    values = dotenv_values(env_file, interpolate=False)
    for name in ("TABLE_API_URL", "TABLE_API_KEY"):
        value = (values.get(name) or "").strip()
        if not value:
            return {"ready": False, "model": model, "reason": f"missing {name}"}, None
        os.environ[name] = value
    api = api_config_from_env()
    request = urllib.request.Request(api.openai_base_url + "/chat/completions", data=json.dumps({
        "model": model, "messages": [{"role": "user", "content": "Reply only OK."}], "max_tokens": 128,
    }).encode(), headers={"Authorization": "Bearer " + api.key, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=45) as response:
            data = json.load(response)
            choice = (data.get("choices") or [{}])[0]
            content = (choice.get("message") or {}).get("content")
            ready = bool(isinstance(content, str) and content.strip()) and not data.get("error")
            return {"ready": ready, "status": response.status, "model": model,
                    "returned_model": data.get("model"), "finish_reason": choice.get("finish_reason"),
                    "usage": data.get("usage"), "reason": None if ready else "no usable text response"}, api
    except urllib.error.HTTPError as exc:
        raw = exc.read(8192).decode(errors="replace")
        try:
            error = json.loads(raw).get("error", {})
            message = str(error.get("message", "")) if isinstance(error, dict) else str(error)
            code = error.get("code") if isinstance(error, dict) else None
        except ValueError:
            message, code = "Non-JSON gateway error", None
        message = message.replace(api.key, "[REDACTED]").replace(api.url, "[API_URL]")[:800]
        return {"ready": False, "model": model, "status": exc.code,
                "error_code": code, "reason": message}, api
    except (OSError, ValueError) as exc:
        return {"ready": False, "model": model, "error_type": type(exc).__name__}, api


def metric(rows):
    from tableflow_bench.analysis.scorer import aggregate
    stats = aggregate(rows)
    stats.update(completion_rate=stats["completed"] / len(rows) if rows else None,
                 estimated_usd_per_trial=stats["cost_usd"] / len(rows) if rows else None,
                 avg_each_trial={str(t): aggregate([r for r in rows if r["trial_index"] == t])["avg"]
                                 for t in sorted({r["trial_index"] for r in rows})})
    return stats


def summarize(output, manifest):
    from tableflow_bench.analysis.common import load_jsonl
    summary = {"benchmark": "t2rbench", "sample_size": 30, "models": {}, "product_commit": COMMIT,
               "metric_kind": "local_proxy_not_official", "sample_languages": manifest["languages"]}
    text = ["## T2RBench Terra / DeepSeek：同30题试测", "",
            "使用冻结单纯效率版5e62d55，compact输出、local Python、extended预算、外层40轮。",
            f"同一30题，固定种子{SEED}，语言分布{manifest['languages']}，不按得分挑选。Our每题1次，历史基线每题3次。", ""]
    for model in MODELS:
        folder = output / model
        rows = load_jsonl(folder / "analysis/t2rbench/our" / model / "results.jsonl")
        pairs = {(r["task_id"], r["trial_index"]) for r in rows}
        if len(pairs) != len(rows) or any(t not in manifest["selected_ids"] or i != 1 for t, i in pairs):
            raise ValueError("unexpected trial pairs")
        readiness = json.loads((folder / "api_preflight.json").read_text()) if (folder / "api_preflight.json").exists() else None
        metrics = {f"historical_{a}": metric(strict_rows(folder / f"historical_{a}.jsonl")) for a in ("our", "claude", "codex")}
        if rows:
            metrics["current_our"] = metric(rows)
        result = {"new_valid_trials": len(rows), "complete": len(rows) == 30,
                  "readiness": readiness, "results": metrics}
        if len(rows) == 30:
            result["avg_gap_vs_historical_pp"] = {a: (metrics["current_our"]["avg"] - metrics[f"historical_{a}"]["avg"]) * 100 for a in ("claude", "codex")}
        ledger = load_jsonl(folder / "gateway_usage.jsonl")
        result["upstream_statuses"] = dict(Counter(str(r.get("status") or r.get("error_type")) for r in ledger))
        if (folder / "timing.json").exists():
            result["timing"] = json.loads((folder / "timing.json").read_text())
        summary["models"][model] = result
        text += [f"## {model}", "", f"新评测有效结果：{len(rows)}/30。", "",
                 "| 方案 | 实验数 | AVG代理分 | NAC | ICC | GEC | 完成率 | 平均时间/题 | 估算USD/题 | 总估算USD |",
                 "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
        for name, stats in metrics.items():
            text.append(f"| {name} | {stats['tasks']} | {stats['avg']:.2%} | {stats['nac']:.2%} | {stats['icc']:.2%} | {stats['gec']:.2%} | {stats['completion_rate']:.2%} | {(stats['latency_ms_mean'] or 0)/1000:.2f}s | ${stats['estimated_usd_per_trial']:.6f} | ${stats['cost_usd']:.6f} |")
        for name, stats in metrics.items():
            vals = list(stats["avg_each_trial"].values())
            if len(vals) == 3:
                text.append(f"\n{name}三次AVG：" + ", ".join(f"{v:.2%}" for v in vals) + f"；极差{(max(vals)-min(vals))*100:.2f}pp。")
        if readiness and not readiness["ready"]:
            text += ["", f"启动受阻：HTTP {readiness.get('status', 'unknown')}，{readiness.get('reason') or readiness.get('error_type')}。尚未生成新的模型评测分数。"]
        elif not result["complete"]:
            text += ["", "尚未完成，历史成绩不代表当前Our结果。"]
        text += [""]
    text += ["## 口径", "",
             "- 本表历史基线严格匹配模型和题号；不同模型的成绩不能混作同模型对比。",
             "- AVG是数字召回、词汇覆盖和报告结构的本地代理，不是官方事实准确率。",
             "- 历史非同期且可能不同网关，Our单次试测不等于三次均值或稳定性验证。",
             "- GPT固定费率：input2、output12、cache_read0.20、cache_write2.50 USD/百万token。DeepSeek沿用历史估算费率5、25、0.50、6.25；并非已验证当前网关售价。估算成本不是实际扣款。",
             "- 凭证只读取指定环境文件，原始密钥不写入产物。预检失败不启动批量任务；模型有效失败不重跑到正确。", ""]
    (output / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    (output / "report.md").write_text("\n".join(text), encoding="utf-8")
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--frozen-root", type=Path, default=REPO.parent / "DataFlow-Table_SDK-efficiency-frozen-5e62d55")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--env-file", type=Path, default=REPO.parent / ".table_api_env")
    parser.add_argument("--model", choices=MODELS)
    parser.add_argument("--run", action="store_true")
    args = parser.parse_args()
    args.frozen_root = args.frozen_root.resolve(); args.output = args.output.resolve()
    imports = bootstrap(args.frozen_root)
    manifest = prepare(args.frozen_root, args.output)
    (args.output / "imports.json").write_text(json.dumps(imports, indent=2))
    summarize(args.output, manifest)
    if not args.run:
        print(json.dumps({"prepared": True, "sample_size": 30, "languages": manifest["languages"]})); return
    if not args.model:
        raise ValueError("run each model in a separate process to isolate gateway configuration")
    folder = args.output / args.model
    if (folder / "timing.json").exists():
        raise ValueError("already launched; do not duplicate paid trials")
    readiness, api = preflight(args.model, args.env_file)
    (folder / "api_preflight.json").write_text(json.dumps(readiness, ensure_ascii=False, indent=2), encoding="utf-8")
    if not readiness["ready"]:
        summarize(args.output, manifest)
        print(json.dumps(readiness, ensure_ascii=False), flush=True)
        raise SystemExit(2)
    os.environ.update({"TABLEFLOW_PROXY_OPENAI_API_BASE": api.openai_base_url, "TABLEFLOW_PROXY_OPENAI_API_KEY": api.key,
                       "OPENAI_TARGET_MODEL": args.model, "INSIGHT_EXECUTION_BACKEND": "local",
                       "INSIGHT_EXECUTION_BUDGET": "extended", "INSIGHT_EFFICIENCY_MODE": "compact", "TABLE_ANALYSIS_MAX_TURNS": "40"})
    for name in ("TABLE_PRICE_JSON", "INSIGHT_SCOPE_MODE", "INSIGHT_QUALITY_MODE"):
        os.environ.pop(name, None)
    (folder / "gateway_manifest.json").write_text(json.dumps({"base_url_sha256": hashlib.sha256(api.openai_base_url.encode()).hexdigest(),
                                                             "wire_model": args.model}, indent=2))
    if not (args.output / "evaluated-code.tar.gz").exists():
        subprocess.run(["git", "archive", "--format=tar.gz", f"--output={args.output / 'evaluated-code.tar.gz'}",
                        COMMIT, "src", "packages/tableflow-bench"], cwd=args.frozen_root, check=True)
    from dabench_format_probe import gateway_accounting
    from tableflow_bench.analysis.runner import run
    start = time.monotonic()
    timing = {"started_utc": datetime.now(timezone.utc).isoformat(), "wall_seconds": 0, "finished": False}
    (folder / "timing.json").write_text(json.dumps(timing))
    try:
        with gateway_accounting(folder / "gateway_usage.jsonl"):
            run(argparse.Namespace(agent="our", benchmark="t2rbench", model=args.model,
                data_root=str(REPO / "packages/tableflow-bench/analysis/data/raw"), output_root=str(folder / "analysis"),
                sample_size=manifest["runnable_release_count"], task_ids_from_sample=str(args.output / "sample30.jsonl"),
                seed=SEED, concurrency=30, trials=1, max_api_attempts=3, resume=False))
        timing["finished"] = True
    finally:
        timing.update(wall_seconds=time.monotonic()-start, ended_utc=datetime.now(timezone.utc).isoformat())
        (folder / "timing.json").write_text(json.dumps(timing, indent=2))
        summarize(args.output, manifest)


if __name__ == "__main__":
    main()
