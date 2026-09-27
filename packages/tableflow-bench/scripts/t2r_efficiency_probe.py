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


def prepare(previous, output, *, baseline_kind="reliability", scope_mode="off"):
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
    prior_launch = previous / "launch.json"
    baseline_commit = json.loads(prior_launch.read_text())["code_commit"] if prior_launch.exists() else "a688667"
    manifest = {**old, "code_hashes": code, "phase": "compact_refinement" if baseline_kind == "efficiency" else "efficiency_only",
                "baseline_commit": baseline_commit, "baseline_kind": baseline_kind, "scope_mode": scope_mode,
                "previous_probe": str(previous.resolve()), "previous_results_sha256": digest(previous_results),
                "sample_sha256": digest(previous / "selected_tasks.jsonl"), "efficiency_mode": "compact",
                "quality_mode": "not_present_on_this_branch", "execution_budget": "extended", "max_turns_outer": 40,
                "gateway_selection": "table", "changes": ["two-string model output, local compatibility adaptation",
                    "shorter system prompt", "bounded default previews with full dataset handles", "remove only exact duplicate JSON stdout"],
                "unchanged": ["execution backend/limits", "route budgets", "scorer", "report serializer", "all 50 task IDs"],
                "caveat": "TABLE gateway differs from historical ONEAPI; costs/timing and model differences confound attribution"}
    if baseline_kind == "efficiency":
        manifest.update(changes=["compact-prompt scope coverage, row grain/denominators, computed comparisons and no unsolicited composite indices"],
                        caveat="same TABLE base URL and model label as efficiency baseline; single repeat trial on a reused development subset, no generalization claim")
    if scope_mode == "declared":
        manifest.update(phase="scoped_compact", changes=["full-frame category inventory", "explicit applied scope filters and question facets",
                                                       "Python execution requires scoped input handles", "coverage reminder in computed results"])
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


def check_scope_regressions(output):
    from tableflow.analysis.tools.datasets import DatasetSession
    from tableflow.analysis.tools.local_executor import LocalAnalysisExecutor
    from tableflow.analysis.tools.scope import prepare_scope, require_scoped_inputs
    from tableflow_bench.analysis.runner import _task_sources
    samples = {f"{t['language']}-{t['index']}":t for t in load_jsonl(output / "selected_tasks.jsonl")}
    results = []
    for task_id, population, where, dimensions, code in (
        ("en-73", "Washington State EVs", "State == 'WA'", ["State", "Make"],
         "result = {'rows': len(df), 'counties': int(df.County.nunique()), 'tesla': int((df.Make == 'TESLA').sum())}"),
        ("en-59", "All original diet categories by region", "", ["Region", "Diet_Type"],
         "result = {'rows': len(df), 'diet_groups': sorted(df.Diet_Type.dropna().unique().tolist())}"),
    ):
        source = _task_sources(REPO / "packages/tableflow-bench/analysis/data/raw", samples[task_id])[1][0]
        session = DatasetSession(source.parent)
        data = session.load({"path": source.name})
        response = prepare_scope(session, {"population": population, "questions": ["Compare original categories within requested geography"],
                                          "datasets": [{"path": data.handle, "where": where, "dimensions": dimensions}]})
        selected = response["datasets"][0]
        require_scoped_inputs(session, {"data": selected["dataset_id"]})
        executor = LocalAnalysisExecutor(output / "offline_scope_checks" / task_id)
        result = executor.execute(session, code, {"data": selected["dataset_id"]})
        if not result["ok"]:
            raise ValueError(f"scope regression failed: {task_id}: {result.get('error')}")
        if task_id == "en-73" and result["result"] != {"rows": 219762, "counties": 39, "tesla": 95150}:
            raise ValueError("geographical filter regression")
        if task_id == "en-59" and result["result"]["diet_groups"] != ["Non-Vegetarian", "Vegan", "Vegetarian"]:
            raise ValueError("original categories were merged")
        results.append({"task_id": task_id, "source_rows": len(data.frame), "selected_rows": selected["rows"],
                        "result": result["result"], "artifact_path": result["artifact_path"]})
    (output / "scope_preflight.json").write_text(json.dumps({"ready": True, "checks": results}, indent=2), encoding="utf-8")
    print(json.dumps({"scope_preflight": results}), flush=True)


def configure_gateway(output, env_file, *, require_same_base=False):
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
    if require_same_base and not identity['same_base_url_as_previous']:
        raise ValueError("refinement requires the same TABLE endpoint as the efficiency baseline")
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
    summary['previous_reliability_our' if manifest['baseline_kind'] == 'reliability' else 'previous_efficiency_our'] = old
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
    costs = [(r.get('usage') or {}).get('cost') for r in usage]
    costs = [value for value in costs if isinstance(value, (float, int))]
    summary['gateway_reported_cost_raw'] = sum(costs) if costs else None
    summary['gateway_cost_field_present_requests'] = len(costs)
    for req in usage:
        stops[str(req.get('status') or req.get('error_type') or 'unknown')] += 1
    summary['runtime_modes'] = dict(modes)
    scope_declarations = []
    for p in root.glob('artifacts/trial-1/sdk_runs/*/executions/**/manifest.json'):
        record = json.loads(p.read_text())
        scope_declarations.extend(value.get('analysis_scope') for value in record.get('datasets', {}).values() if value.get('analysis_scope'))
    summary['executed_scopes'] = len(scope_declarations)
    summary['unique_scope_plans'] = len({x['scope_id'] for x in scope_declarations})
    summary['result_statuses'] = dict(result_status)
    summary['gateway_statuses'] = dict(stops)
    summary['gateway_input_tokens'] = sum((r.get('usage') or {}).get('prompt_tokens', 0) for r in usage)
    summary['gateway_output_tokens'] = sum((r.get('usage') or {}).get('completion_tokens', 0) for r in usage)
    report = output / 'report.md'
    text = report.read_text().replace('沿用 ONEAPI', '本轮使用 TABLE（上一轮为 ONEAPI）').replace(
        '本轮不修改产品核心、工具预算或评分算法。', '本轮只做效率优化，工具预算和评分算法不变，不含效果轮检查。')
    if not costs:
        text = text.replace('网关 usage.cost 原始累计 0.00000000，单位未确认，不作为美元扣款。',
                            '网关未返回 usage.cost，实际扣款未知，不能把缺失字段当成零成本。')
    if manifest['baseline_kind'] == 'efficiency':
        text = text.replace('本轮使用 TABLE（上一轮为 ONEAPI）', '沿用效率版相同 TABLE 地址和模型标签')
        text = text.replace('本轮只做效率优化', '本轮在紧凑效率版上改进分析范围和计算口径提示')
    text += '\n## 效率轮与上一轮可靠性版本\n\n| 方案 | AVG代理分 | 完成率 | 平均时间/题 | P95 | 估算USD/题 | 总估算USD |\n|---|---:|---:|---:|---:|---:|---:|\n'
    old_label = '上一轮效率版' if manifest['baseline_kind'] == 'efficiency' else '上一轮可靠性优化'
    for label, m in [(old_label, old)] + ([('本轮候选版', summary['results']['optimized_our'])] if rows else []):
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
    if manifest['baseline_kind'] == 'efficiency':
        text = text.replace('## 效率轮与上一轮可靠性版本', '## 效率版上的效果改进')
        text = text.replace('新旧使用不同网关，不能将所有效果、耗时或用量差异归因于效率优化。',
                            '与效率版对比已固定相同TABLE地址与模型标签，但底层路由/随机性仍可能变化；CC/Codex历史基线仍非同期且不同网关。')
        text += ('\n## 本轮针对的bad case\n\n'
                 '- 显式匹配用户要求的细分类别，不能用母类别总量替代；歧义须区分说明。\n'
                 '- 对比使用一致时间、筛选和缺失值口径，区分行/人/事件和分子分母。\n'
                 '- 排名、差值、百分比和极值在Python中计算，保留符号、单位和并列项，不在正文重新心算。\n'
                 '- 不生成用户未要求的综合评分或权重；核对摘要与表格一致，不新增审核schema或二次模型校验。\n'
                 '- 未改变空返回判定或API重试规则。en-64独立请求已复现上游HTTP200但空内容和无工具调用，不按题号绕过或改问法。\n')
    if manifest.get('scope_mode') == 'declared':
        text = text.replace('本轮在紧凑效率版上改进分析范围和计算口径提示', '本轮在紧凑版上增加显式数据范围准备工具')
        text += ('\n## 显式范围与问题覆盖\n\n'
                 '- describe_table增加全量类别计数的有限预览，不将头几行当作全表人口/地域范围。\n'
                 '- prepare_analysis按真实数据应用where，记录筛选前后行数、原始类别、目标总体及问题清单；执行器在此模式下拒绝未声明范围的句柄。\n'
                 '- 范围声明由模型选择，工具只保证过滤实际执行，不能保证模型理解用户意图正确。任意Python仍可在作用域内合并类别，故不能声称完全禁止错误分组。\n'
                 '- 保持answer/summary两字段，不加入效果轮审查schema或固定第二模型；缺失比较在原预算内按需补算。\n'
                 f"- 执行快照记录的scope引用数：{len(scope_declarations)}；唯一范围计划数：{summary['unique_scope_plans']}。\n")
    report.write_text(text, encoding='utf-8')
    (output/'summary.json').write_text(json.dumps(summary,ensure_ascii=False,indent=2),encoding='utf-8')
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--previous', type=Path, default=REPO/'runs/t2r-reliability50-sonnet-20260922')
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--env-file',type=Path,default=REPO.parent/'.table_api_env')
    parser.add_argument('--run',action='store_true')
    parser.add_argument('--baseline-kind',choices=('reliability','efficiency'),default='reliability')
    parser.add_argument('--scope-mode',choices=('off','declared'),default='off')
    parser.add_argument('--check-scope',action='store_true')
    args = parser.parse_args(); args.output=args.output.resolve()
    manifest=prepare(args.previous,args.output,baseline_kind=args.baseline_kind,scope_mode=args.scope_mode)
    summary=summarize(args.output,manifest)
    if args.check_scope:
        if (args.output/'scope_preflight.json').exists():
            raise ValueError('scope preflight already exists')
        check_scope_regressions(args.output)
    if not args.run:
        print(json.dumps({'prepared':True,'sample_size':50,'baseline':manifest['baseline_commit']})); return
    if (args.output/'timing.json').exists():
        raise ValueError('already started; do not duplicate paid trials')
    if subprocess.check_output(['git','status','--porcelain','--untracked-files=no'],cwd=REPO,text=True):
        raise ValueError('commit code before launching frozen evaluation')
    if args.scope_mode == 'declared' and not json.loads((args.output/'scope_preflight.json').read_text()).get('ready'):
        raise ValueError('offline scope regression checks required before model run')
    configure_gateway(args.output,args.env_file,require_same_base=args.baseline_kind=='efficiency')
    commit=subprocess.check_output(['git','rev-parse','HEAD'],cwd=REPO,text=True).strip()
    (args.output/'launch.json').write_text(json.dumps({'code_commit':commit,'baseline':manifest['baseline_commit'],'effect_round_disabled':True},indent=2))
    subprocess.run(['git','archive','--format=tar.gz',f"--output={args.output/'evaluated-code.tar.gz'}",commit,
                    'src/tableflow/analysis','src/tableflow/core','packages/tableflow-bench'],cwd=REPO,check=True)
    os.environ.update({'INSIGHT_EXECUTION_BACKEND':'local','INSIGHT_EXECUTION_BUDGET':'extended',
                       'INSIGHT_EFFICIENCY_MODE':'compact','INSIGHT_SCOPE_MODE':args.scope_mode,'TABLE_ANALYSIS_MAX_TURNS':'40'})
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
