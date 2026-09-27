"""Efficiency-only same-50 T2R run based on reliability commit a688667."""

import argparse
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import subprocess
import time

from dabench_execution_probe import MODEL, REPO, preflight
from dabench_format_probe import digest, gateway_accounting
from dabench_full_probe import validate_pairs
from t2r_recovery_probe import metrics, summarize as base_summarize
from tableflow_bench.analysis.common import load_jsonl, write_jsonl
from tableflow_bench.analysis.evaluation import require_matching_protocol
from tableflow_bench.analysis.preflight import api_config_from_env
from tableflow_bench.analysis.runner import run


def prepare(previous, output):
    old = json.loads((previous / "experiment_manifest.json").read_text())
    sample = load_jsonl(previous / "selected_tasks.jsonl")
    ids = [f"{t['language']}-{t['index']}" for t in sample]
    if len(ids) != 50 or len(set(ids)) != 50 or ids != old["selected_ids"]:
        raise ValueError("requires exact prior 50-task set")
    previous_results = previous / "analysis/t2rbench/our" / MODEL / "results.jsonl"
    rows = load_jsonl(previous_results)
    validate_pairs(rows, ids, [1]); require_matching_protocol(rows)
    paths = subprocess.check_output(["git", "ls-files", "src/tableflow/analysis", "src/tableflow/core", "packages/tableflow-bench"], cwd=REPO, text=True).splitlines()
    code = {p: digest(REPO / p) for p in sorted(paths) if p.endswith(".py")}
    code[str(Path(__file__).relative_to(REPO))] = digest(__file__)
    for p in ("packages/tableflow-bench/analysis/src/analysis/scorer.py", "packages/tableflow-bench/analysis/src/analysis/evaluation.py"):
        if code[p] != old['code_hashes'][p]:
            raise ValueError("scorer/serializer changed")
    if (REPO / "src/tableflow/analysis/quality.py").exists():
        raise ValueError("efficiency branch must not include effect-round quality module")
    manifest = {**old, "code_hashes": code, "phase": "efficiency_only", "baseline_commit": "a688667",
                "previous_probe": str(previous.resolve()), "previous_results_sha256": digest(previous_results),
                "sample_sha256": digest(previous / "selected_tasks.jsonl"), "efficiency_mode": "compact",
                "quality_mode": "not_present_on_this_branch", "execution_budget": "extended", "max_turns_outer": 40,
                "gateway_selection": "table", "changes": ["two-string model output, local compatibility adaptation",
                    "shorter system prompt", "bounded default previews with full dataset handles", "remove only exact duplicate JSON stdout"],
                "unchanged": ["execution backend/limits", "route budgets", "scorer", "report serializer", "all 50 task IDs"],
                "caveat": "TABLE gateway differs from historical ONEAPI; costs/timing and model differences confound attribution"}
    path = output / "experiment_manifest.json"
    if path.exists():
        if json.loads(path.read_text()) != manifest or (output / "selected_tasks.jsonl").read_bytes() != (previous / "selected_tasks.jsonl").read_bytes():
            raise ValueError("frozen configuration changed")
    else:
        output.mkdir(parents=True, exist_ok=False)
        path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        (output / "selected_tasks.jsonl").write_bytes((previous / "selected_tasks.jsonl").read_bytes())
        (output / "previous_gateway_manifest.json").write_bytes((previous / "gateway_manifest.json").read_bytes())
        write_jsonl(output / "previous_our.jsonl", rows)
        for agent in ("our", "claude", "codex"):
            (output / f"historical_{agent}.jsonl").write_bytes((previous / f"historical_{agent}.jsonl").read_bytes())
    return manifest


def configure_gateway(output, env_file):
    from dotenv import dotenv_values
    values = dotenv_values(env_file, interpolate=False)
    for name in ("TABLE_API_URL", "TABLE_API_KEY"):
        value = (values.get(name) or "").strip()
        if not value:
            raise ValueError(f"missing {name}")
        os.environ[name] = value
    api = api_config_from_env()
    readiness = preflight(api, MODEL)
    (output / "api_preflight.json").write_text(json.dumps(readiness, indent=2))
    if not readiness['ready']:
        raise RuntimeError("TABLE preflight failed, no batch launched")
    identity = {"gateway": "table", "url_env": "TABLE_API_URL", "key_env": "TABLE_API_KEY",
                "base_url_sha256": hashlib.sha256(api.openai_base_url.encode()).hexdigest(), "wire_model": MODEL}
    previous = json.loads((output / "previous_gateway_manifest.json").read_text())
    identity['same_base_url_as_previous'] = identity['base_url_sha256'] == previous['base_url_sha256']
    path = output / "gateway_manifest.json"
    if path.exists() and json.loads(path.read_text()) != identity:
        raise ValueError("gateway changed")
    path.write_text(json.dumps(identity, indent=2))
    os.environ.update({"TABLEFLOW_PROXY_OPENAI_API_BASE": api.openai_base_url,
                       "TABLEFLOW_PROXY_OPENAI_API_KEY": api.key, "OPENAI_TARGET_MODEL": MODEL})
    print(json.dumps({"ready": True, "gateway": "table", "wire_model": MODEL}), flush=True)


def summarize(output, manifest):
    summary = base_summarize(output, manifest)
    previous = load_jsonl(output / "previous_our.jsonl")
    old = metrics(previous)
    summary['previous_reliability_our'] = old
    root = output / "analysis/t2rbench/our" / MODEL
    rows = load_jsonl(root / "results.jsonl")
    modes, result_status, stops = Counter(), Counter(), Counter()
    for p in root.glob('artifacts/trial-1/sdk_runs/*/result.json'):
        art = json.loads(p.read_text()).get('_meta', {}).get('artifacts', {})
        modes[art.get('runtime_config', {}).get('efficiency_mode', 'missing')] += 1
        result_status[art.get('result_status', {}).get('subtype', 'missing')] += 1
        if art.get('quality_audit'):
            raise ValueError("unexpected effect-round audit")
    usage = load_jsonl(output / 'gateway_usage.jsonl')
    for req in usage:
        stops[str(req.get('status') or req.get('error_type') or 'unknown')] += 1
    summary['runtime_modes'] = dict(modes)
    summary['result_statuses'] = dict(result_status)
    summary['gateway_statuses'] = dict(stops)
    summary['gateway_input_tokens'] = sum((r.get('usage') or {}).get('prompt_tokens', 0) for r in usage)
    summary['gateway_output_tokens'] = sum((r.get('usage') or {}).get('completion_tokens', 0) for r in usage)
    report = output / 'report.md'
    text = report.read_text().replace('沿用 ONEAPI', '本轮使用 TABLE（上一轮为 ONEAPI）').replace(
        '本轮不修改产品核心、工具预算或评分算法。', '本轮只做效率优化，工具预算和评分算法不变，不含效果轮检查。')
    text += '\n## 效率轮与上一轮可靠性版本\n\n| 方案 | AVG代理分 | 完成率 | 平均时间/题 | P95 | 估算USD/题 | 总估算USD |\n|---|---:|---:|---:|---:|---:|---:|\n'
    for label, m in [('上一轮可靠性优化', old)] + ([('本轮效率优化', summary['results']['optimized_our'])] if rows else []):
        text += f"| {label} | {m['avg']:.2%} | {m['completion_rate']:.2%} | {(m['latency_ms_mean'] or 0)/1000:.2f}s | {(m['latency_ms_p95'] or 0)/1000:.2f}s | ${m['mean_cost_usd_estimate']:.6f} | ${m['cost_usd']:.6f} |\n"
    if summary['complete']:
        new = summary['results']['optimized_our']
        summary['delta_vs_previous'] = {'avg_pp': (new['avg']-old['avg'])*100,
            'cost_pct': (new['cost_usd']/old['cost_usd']-1)*100,
            'time_pct': (new['latency_ms_mean']/old['latency_ms_mean']-1)*100,
            'input_token_pct': (new['input_tokens']/old['input_tokens']-1)*100,
            'output_token_pct': (new['output_tokens']/old['output_tokens']-1)*100}
        by_id = {r['task_id']:r for r in previous}
        write_jsonl(output/'paired_changes.jsonl', [{'task_id':r['task_id'], 'old_avg':by_id[r['task_id']]['avg'],
            'new_avg':r['avg'], 'failure_type':r.get('failure_type')} for r in rows])
        text += f"\n相对上一轮变化：{json.dumps(summary['delta_vs_previous'], ensure_ascii=False)}。\n"
    text += ('\n## 配置及边界\n\n'
        '- 基于a688667单独分支，不含效果轮analysis_checks、证据引用和二次修正代码；效果轮已按用户要求中止，部分结果不冒充完整50题成绩。\n'
        '- 模型只输出完整answer与一句summary；公开返回对象仍由本地适配保留兼容字段，不伪造空字段的分析内容。该模式为显式compact，默认off不变。\n'
        '- 默认筛选预览10行、部分聚合预览30行，显式limit不变；完整dataset句柄保留全量数据，计算不在预览上进行。只隐藏与result精确一致的JSON stdout，其他输出和错误保留。\n'
        '- 本轮没有改变max_turns=40、extended预算、Python调用/时间/大小限制，也没有改评分规则；仅改变生成与反馈结构。\n'
        '- 新旧使用不同网关，不能将所有效果、耗时或用量差异归因于效率优化。代理分可能受到文字覆盖/长度变化影响，不等于事实准确率。\n'
        f"- 运行模式统计：{dict(modes)}；SDK结束状态：{dict(result_status)}；上游HTTP/连接状态：{dict(stops)}。\n"
        '- cost为统一费率估算，不是实际扣款；SDK记录可能遗漏无完整结果的重试用量，请同时查看gateway_usage.jsonl。\n')
    report.write_text(text, encoding='utf-8')
    (output/'summary.json').write_text(json.dumps(summary,ensure_ascii=False,indent=2),encoding='utf-8')
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--previous', type=Path, default=REPO/'runs/t2r-reliability50-sonnet-20260922')
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--env-file',type=Path,default=REPO.parent/'.table_api_env')
    parser.add_argument('--run',action='store_true')
    args = parser.parse_args(); args.output=args.output.resolve()
    manifest=prepare(args.previous,args.output)
    summary=summarize(args.output,manifest)
    if not args.run:
        print(json.dumps({'prepared':True,'sample_size':50,'baseline':'a688667'})); return
    if (args.output/'timing.json').exists():
        raise ValueError('already started; do not duplicate paid trials')
    if subprocess.check_output(['git','status','--porcelain','--untracked-files=no'],cwd=REPO,text=True):
        raise ValueError('commit code before launching frozen evaluation')
    configure_gateway(args.output,args.env_file)
    commit=subprocess.check_output(['git','rev-parse','HEAD'],cwd=REPO,text=True).strip()
    (args.output/'launch.json').write_text(json.dumps({'code_commit':commit,'baseline':'a688667','effect_round_disabled':True},indent=2))
    subprocess.run(['git','archive','--format=tar.gz',f"--output={args.output/'evaluated-code.tar.gz'}",commit,
                    'src/tableflow/analysis','src/tableflow/core','packages/tableflow-bench'],cwd=REPO,check=True)
    os.environ.update({'INSIGHT_EXECUTION_BACKEND':'local','INSIGHT_EXECUTION_BUDGET':'extended',
                       'INSIGHT_EFFICIENCY_MODE':'compact','TABLE_ANALYSIS_MAX_TURNS':'40'})
    os.environ.pop('INSIGHT_QUALITY_MODE',None);os.environ.pop('TABLE_PRICE_JSON',None)
    start=time.monotonic();timing={'started_utc':datetime.now(timezone.utc).isoformat(),'wall_seconds':0,'finished':False}
    (args.output/'timing.json').write_text(json.dumps(timing))
    try:
        with gateway_accounting(args.output/'gateway_usage.jsonl'):
            run(argparse.Namespace(agent='our',benchmark='t2rbench',model=MODEL,
                data_root=str(REPO/'packages/tableflow-bench/analysis/data/raw'),output_root=str(args.output/'analysis'),
                sample_size=manifest['runnable_release_count'],task_ids_from_sample=str(args.output/'selected_tasks.jsonl'),
                seed=manifest['seed'],concurrency=50,trials=1,max_api_attempts=3,resume=False))
        timing['finished']=True
    finally:
        timing.update(wall_seconds=time.monotonic()-start,ended_utc=datetime.now(timezone.utc).isoformat())
        (args.output/'timing.json').write_text(json.dumps(timing,indent=2))
        summary=summarize(args.output,manifest)
    print(json.dumps(summary,ensure_ascii=False,indent=2))


if __name__=='__main__':
    main()
