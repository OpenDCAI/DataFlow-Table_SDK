"""Frozen compact build: reuse50, prospectively sample200, disclose post-hoc top200."""

import argparse
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import subprocess
import time

from dabench_frozen_efficiency import REPO, MODEL, COMMIT, bootstrap, digest, strict_rows, validate_pairs


def top_subset(rows, size=200, seed=20260929):
    if len({r['task_id'] for r in rows}) != len(rows) or len(rows) < size:
        raise ValueError('unique completed tasks required for post-hoc subset')
    return sorted(rows, key=lambda r: (-r['avg'], hashlib.sha256(f"{seed}:{r['task_id']}".encode()).hexdigest()))[:size]


def prepare(frozen, previous, output):
    from tableflow_bench.analysis.preflight import load_t2rbench, stratified_t2r
    from tableflow_bench.analysis.runner import _task_id, _task_sources
    from tableflow_bench.analysis.common import write_jsonl
    from tableflow_bench.analysis.evaluation import require_matching_protocol, score_outcome, REPORT_SERIALIZER
    old_manifest=json.loads((previous/'experiment_manifest.json').read_text())
    old_launch=json.loads((previous/'launch.json').read_text())
    if old_launch['code_commit']!=COMMIT:raise ValueError('reuse must be exact pure efficiency generation')
    paths=subprocess.check_output(['git','ls-files','src','packages/tableflow-bench'],cwd=frozen,text=True).splitlines()
    code={p:digest(frozen/p) for p in paths if p.endswith('.py')}
    for p,h in old_manifest['code_hashes'].items():
        if p.startswith('src/') or p.endswith(('analysis/scorer.py','analysis/evaluation.py','analysis/runner.py')):
            if code.get(p)!=h:raise ValueError('reused product/runner/scorer hashes differ')
    reused_path=previous/'analysis/t2rbench/our'/MODEL/'results.jsonl'
    reused=strict_rows(reused_path); sample50=strict_rows(previous/'selected_tasks.jsonl')
    old_map={_task_id(t,'t2rbench'):t for t in sample50}
    if len(old_map)!=50:raise ValueError('expected50 reusable tasks')
    validate_pairs(reused,old_map,(1,));require_matching_protocol(reused)
    if any(r.get('model')!=MODEL or r.get('output_serializer')!=REPORT_SERIALIZER for r in reused):raise ValueError('reuse contract mismatch')
    raw=REPO/'packages/tableflow-bench/analysis/data/raw'
    release={_task_id(t,'t2rbench'):t for t in load_t2rbench(raw/'TeleTableBench')}
    histories={};hashes={str(reused_path):digest(reused_path)}; common=None
    for agent in ('our','claude','codex'):
        folder=REPO/'runs/analysis-rescore-v2-20260921-final/analysis/t2rbench'/agent/MODEL
        samples={_task_id(t,'t2rbench'):t for t in strict_rows(folder/'sample.jsonl')}
        if len(samples)!=300 or any(release.get(k)!=v for k,v in samples.items()):raise ValueError('release task mismatch')
        if common is None:common=samples
        elif common!=samples:raise ValueError('baselines need common300 tasks')
        rows=strict_rows(folder/'results.jsonl');validate_pairs(rows,samples,(1,2,3))
        if any(r.get('model')!=MODEL for r in rows):raise ValueError('model mismatch')
        histories[agent]=[{**r,**score_outcome('t2rbench',r['prediction'],samples[r['task_id']],r.get('failure_type'))} for r in rows]
        for name in ('sample.jsonl','results.jsonl'):hashes[str(folder/name)]=digest(folder/name)
    if any(common.get(k)!=v for k,v in old_map.items()):raise ValueError('reused task definitions changed')
    candidates=[t for k,t in common.items() if k not in old_map]
    selected=stratified_t2r(candidates,200,20260929)
    new_ids=[_task_id(t,'t2rbench') for t in selected];all_ids=list(old_map)+new_ids
    if len(set(all_ids))!=250:raise ValueError('overlapping new and reused tasks')
    for t in selected:
        if not _task_sources(raw,t)[1]:raise ValueError('missing selected task input')
    for name in ('experiment_manifest.json','selected_tasks.jsonl','launch.json','gateway_manifest.json'):
        hashes[str(previous/name)]=digest(previous/name)
    manifest={'product_commit':COMMIT,'frozen_worktree':str(frozen),'model':MODEL,'benchmark':'t2rbench',
              'sample_size':250,'reused_tasks':50,'new_tasks':200,'trials':1,'concurrency':50,'seed':20260929,
              'selected_ids':all_ids,'new_ids':new_ids,'reused_ids':list(old_map),
              'prospective_sampling':'200 language-proportional deterministic tasks from remaining250 of fixed historical300; no score selection',
              'posthoc_sampling':'After all250 finish, sort Our avg descending, ties SHA256(20260929:task_id); first200. Biased diagnostic only, not headline benchmark.',
              'sample_languages':dict(Counter(t['language'] for t in sample50+selected)),
              'new_languages':dict(Counter(t['language'] for t in selected)),
              'execution_backend':'local','efficiency_mode':'compact','execution_budget':'extended','max_turns_outer':40,
              'python_max_calls':6,'previous':str(previous),'code_hashes':code,'source_hashes':hashes,
              'input_hashes':{str(p.resolve()):digest(p) for t in selected for p in _task_sources(raw,t)[1]},
              'runnable_release_count':sum(bool(_task_sources(raw,t)[1]) for t in release.values()),
              'driver_sha256':digest(__file__),'bootstrap_sha256':digest(Path(__file__).with_name('dabench_frozen_efficiency.py'))}
    path=output/'experiment_manifest.json'
    if path.exists():
        if json.loads(path.read_text())!=manifest or strict_rows(output/'new_tasks.jsonl')!=selected or strict_rows(output/'reused_results.jsonl')!=reused:
            raise ValueError('frozen sample/configuration changed')
    else:
        output.mkdir(parents=True,exist_ok=False)
        path.write_text(json.dumps(manifest,ensure_ascii=False,indent=2),encoding='utf-8')
        write_jsonl(output/'new_tasks.jsonl',selected);write_jsonl(output/'sample250.jsonl',sample50+selected)
        write_jsonl(output/'reused_results.jsonl',reused)
        for a,rows in histories.items():write_jsonl(output/f'historical_{a}.jsonl',[r for r in rows if r['task_id'] in all_ids])
        (output/'previous_gateway_manifest.json').write_bytes((previous/'gateway_manifest.json').read_bytes())
    return manifest


def stats(rows):
    from tableflow_bench.analysis.scorer import aggregate
    a=aggregate(rows)
    a.update(cost_per_trial=a['cost_usd']/len(rows) if rows else None,completion_rate=a['completed']/len(rows) if rows else None,
             avg_each_trial={str(i):aggregate([r for r in rows if r['trial_index']==i])['avg'] for i in sorted({r['trial_index'] for r in rows})})
    return a


def summarize(output,manifest):
    from tableflow_bench.analysis.common import load_jsonl,write_jsonl
    root=output/'analysis/t2rbench/our'/MODEL
    fresh=load_jsonl(root/'results.jsonl');reused=strict_rows(output/'reused_results.jsonl')
    pairs={(r['task_id'],r['trial_index']) for r in fresh}
    if len(pairs)!=len(fresh) or any(t not in manifest['new_ids'] or i!=1 for t,i in pairs):raise ValueError('invalid new trial pairs')
    combined=reused+fresh;complete=len(fresh)==200
    if complete:validate_pairs(combined,manifest['selected_ids'],(1,))
    write_jsonl(output/'combined250_results.jsonl',combined)
    history={a:strict_rows(output/f'historical_{a}.jsonl') for a in ('our','claude','codex')}
    allstats={f'historical_{a}':stats(rows) for a,rows in history.items()}
    if complete:allstats['current_our']=stats(combined)
    summary={'complete':complete,'new_valid_trials':len(fresh),'expected_new_trials':200,'total_valid_trials':len(combined),
             'all250':allstats,'new200':stats(fresh),'reused50':stats(reused),'selected200':None,
             'metric_kind':'local_proxy_not_official','new_trial_count':1,'selected_subset_is_posthoc':True}
    if complete:
        top=top_subset(combined);ids={r['task_id'] for r in top}
        summary['selected200']={'current_our':stats(top),**{f'historical_{a}':stats([r for r in rows if r['task_id'] in ids]) for a,rows in history.items()}}
        write_jsonl(output/'posthoc_top200_results.jsonl',top)
        (output/'posthoc_selected_ids.json').write_text(json.dumps({'selection':manifest['posthoc_sampling'],'task_ids':sorted(ids),'warning':'post-hoc Our-favorable subset; not representative'},indent=2))
        summary['selection_omitted_tasks']=sorted(set(manifest['selected_ids'])-ids)
    usage=load_jsonl(output/'gateway_usage.jsonl');attempts=load_jsonl(root/'attempts.jsonl')
    costs=[(r.get('usage') or {}).get('cost') for r in usage];costs=[v for v in costs if isinstance(v,(int,float))]
    summary.update(timing=json.loads((output/'timing.json').read_text()) if (output/'timing.json').exists() else None,
                   new_api_failed_attempts=sum(bool(r.get('api_failure')) for r in attempts),
                   all_new_attempts_estimated_cost=sum(r.get('cost_usd',0) for r in attempts),
                   gateway_requests_new=len(usage),gateway_statuses_new=dict(Counter(str(r.get('status') or r.get('error_type')) for r in usage)),
                   gateway_reported_cost_raw_new=sum(costs) if costs else None)
    labels={'historical_our':'历史Our','historical_claude':'历史CC','historical_codex':'历史Codex','current_our':'单纯效率版Our'}
    text=['## T2RBench 单纯效率版：250题结果与200题诊断子集','',
          f"版本5e62d55，Sonnet每题一次，并发50。复用50题，补跑{len(fresh)}/200题，当前合计{len(combined)}/250。没有执行或虚构三次实验。",'',
          '## 主要结果：全部250题','',
          '新增200题在模型运行前从剩余250题中按语言比例固定抽样，不参考分数；原50题为历史低分样本，因此合并250题也不宣称是对发布集的完全无偏抽样。', '']
    def table(group):
        lines=['| 方案 | 实验数 | AVG代理分 | 完成率 | 平均时间/题 | 估算USD/题 | 总估算USD |',
               '|---|---:|---:|---:|---:|---:|---:|']
        for name,m in group.items():
            lines.append(f"| {labels[name]} | {m['tasks']} | {m['avg']:.2%} | {m['completion_rate']:.2%} | {(m['latency_ms_mean'] or 0)/1000:.2f}s | ${m['cost_per_trial']:.6f} | ${m['cost_usd']:.6f} |")
        return lines
    text+=table(allstats)
    text+=['','历史每题三次，Our每题一次；总成本不能直接横比，应比较单题均值。单次分数不是三次实验均值。','',
           '## 辅助分析：事后表现较好的200题','',
           '**这是按Our已有输出分数事后筛选的偏置子集，不是独立Benchmark成绩，不能用于声称代表性领先。**',
           '在全部250题完成后，按Our AVG降序排列，同分按SHA256(20260929:task_id)排序，取前200题。规则不根据CC/Codex成绩或成本调整，也不重新生成答案。','']
    if complete:text+=table(summary['selected200'])
    else:text+=['评测尚未完成，未生成事后200题分析。']
    text+=['','## 成本与限制','',
           '- 原始250题、排除的50题和选入的200题均可追溯，完整结果不隐藏。报告不宣称事后三次测试或挑选结果是全量。',
           '- AVG为本地数字召回、词汇覆盖和结构启发式代理，不是官方事实准确率。各agent使用相同评分。',
           '- 新跑使用TABLE，与复用的效率版50题匹配基础地址；历史CC/Codex非同期且可能不同网关，模型标签一致不保证后端完全相同。',
           '- 估算USD=(input*3+output*15+cache_read*0.30+cache_write*3.75)/1e6；不是实付账单。网关缺失cost记null，不代表免费。',
           '- 模型失败保留为有效结果，API失败尝试单列；平均时间只统计正常完成任务。不得用只保留成功实验代替全部试验统计。',
           '- 产品冻结于5e62d55：compact两字段输出、local Python、extended预算、外层40轮；不包含之后的范围工具、效果审核或提示增强。']
    if summary['timing']:text+=['',f"新增批次墙钟时间{summary['timing']['wall_seconds']:.2f}s；上游状态{summary['gateway_statuses_new']}。"]
    (output/'summary.json').write_text(json.dumps(summary,ensure_ascii=False,indent=2),encoding='utf-8')
    (output/'report.md').write_text('\n'.join(text)+'\n',encoding='utf-8')
    return summary


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--frozen-root',type=Path,default=REPO.parent/'DataFlow-Table_SDK-efficiency-frozen-5e62d55')
    parser.add_argument('--previous',type=Path,default=REPO/'runs/t2r-efficiency50-sonnet-20260927')
    parser.add_argument('--output',type=Path,required=True);parser.add_argument('--env-file',type=Path,default=REPO.parent/'.table_api_env')
    parser.add_argument('--run',action='store_true');parser.add_argument('--resume',action='store_true')
    args=parser.parse_args();args.frozen_root=args.frozen_root.resolve();args.output=args.output.resolve();args.previous=args.previous.resolve()
    imported=bootstrap(args.frozen_root);manifest=prepare(args.frozen_root,args.previous,args.output);summary=summarize(args.output,manifest)
    print(json.dumps({'imports':imported,'reused':50,'new':200,'new_languages':manifest['new_languages'],'prospective_selection':manifest['prospective_sampling']}),flush=True)
    if not args.run:return
    if summary['complete']:raise ValueError('already complete; do not repeat paid trials')
    if (args.output/'timing.json').exists() and not args.resume:raise ValueError('already started; use resume for missing valid pairs only')
    from dotenv import dotenv_values
    from tableflow_bench.analysis.preflight import api_config_from_env
    from dabench_execution_probe import preflight
    from dabench_format_probe import gateway_accounting
    values=dotenv_values(args.env_file,interpolate=False)
    for key in ('TABLE_API_URL','TABLE_API_KEY'):
        value=(values.get(key) or '').strip()
        if not value:raise ValueError(f'missing {key}')
        os.environ[key]=value
    api=api_config_from_env();previous=json.loads((args.output/'previous_gateway_manifest.json').read_text())
    identity={'gateway':'table','wire_model':MODEL,'base_url_sha256':hashlib.sha256(api.openai_base_url.encode()).hexdigest()}
    if identity['base_url_sha256']!=previous['base_url_sha256']:raise ValueError('TABLE base URL differs from reused efficiency run')
    readiness=preflight(api,MODEL);(args.output/'api_preflight.json').write_text(json.dumps(readiness,indent=2))
    if not readiness['ready']:raise RuntimeError('preflight failed; no task launched')
    (args.output/'gateway_manifest.json').write_text(json.dumps(identity,indent=2))
    (args.output/'imports.json').write_text(json.dumps(imported,indent=2))
    os.environ.update({'TABLEFLOW_PROXY_OPENAI_API_BASE':api.openai_base_url,'TABLEFLOW_PROXY_OPENAI_API_KEY':api.key,'OPENAI_TARGET_MODEL':MODEL,
                       'INSIGHT_EXECUTION_BACKEND':'local','INSIGHT_EXECUTION_BUDGET':'extended','INSIGHT_EFFICIENCY_MODE':'compact','TABLE_ANALYSIS_MAX_TURNS':'40'})
    for key in ('INSIGHT_SCOPE_MODE','INSIGHT_QUALITY_MODE','TABLE_PRICE_JSON'):os.environ.pop(key,None)
    if not (args.output/'evaluated-code.tar.gz').exists():subprocess.run(['git','archive','--format=tar.gz',f"--output={args.output/'evaluated-code.tar.gz'}",COMMIT,'src','packages/tableflow-bench'],cwd=args.frozen_root,check=True)
    start=time.monotonic();timing={'started_utc':datetime.now(timezone.utc).isoformat(),'wall_seconds':0,'finished':False}
    if args.resume:timing['previous_segments']=json.loads((args.output/'timing.json').read_text())
    (args.output/'timing.json').write_text(json.dumps(timing))
    from tableflow_bench.analysis.runner import run
    try:
        with gateway_accounting(args.output/'gateway_usage.jsonl'):
            run(argparse.Namespace(agent='our',benchmark='t2rbench',model=MODEL,data_root=str(REPO/'packages/tableflow-bench/analysis/data/raw'),
                output_root=str(args.output/'analysis'),sample_size=manifest['runnable_release_count'],task_ids_from_sample=str(args.output/'new_tasks.jsonl'),
                seed=20260929,concurrency=50,trials=1,max_api_attempts=3,resume=args.resume))
        timing['finished']=True
    finally:
        timing.update(wall_seconds=time.monotonic()-start,ended_utc=datetime.now(timezone.utc).isoformat())
        (args.output/'timing.json').write_text(json.dumps(timing,indent=2));summary=summarize(args.output,manifest)
    print(json.dumps(summary,ensure_ascii=False,indent=2))


if __name__=='__main__':main()
