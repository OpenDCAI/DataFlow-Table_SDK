"""Present existing scored records only; never dispatch inference or invent R1 recovery."""

import argparse
import copy
import hashlib
import json
from pathlib import Path
import statistics

import report_latest_our_campaign as report

ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT / 'packages/tableflow-bench/extraction/evaluation_artifacts'
EVIDENCE = BASE / 'extraction_anomaly_resolution_20261108'
AGENTS = ('our', 'claude-code', 'codex')
LABELS = {'our': '新版 Our', 'claude-code': 'Claude Code', 'codex': 'Codex'}
MODELS = {'claude-sonnet-5': 'Claude Sonnet 5', 'gpt-5.6-terra': 'GPT-5.6-Terra',
          'deepseek-v4-flash': 'DeepSeek V4 Flash'}


def read(path):
    return json.loads(path.read_bytes())


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def verified_source(row, benchmark, model):
    if row['source_file'] == 'summary.json':
        path = report.source_path(BASE / 'latest_our_campaign_20261105', benchmark, model, row['run'])
    else:
        paths = [directory / row['source_file'] for directory in (BASE / 'latest_our_campaign_20261105', EVIDENCE)]
        present = [path for path in paths if path.is_file()]
        if len(present) != 1:
            raise ValueError('One authoritative Our source is required.')
        path = present[0]
    if not report.evidence_digest_matches(path.read_bytes(), row['source_sha256']):
        raise ValueError('A saved Our result differs from its source evidence.')
    current = report.read_closed(path, benchmark, model, row['run'])
    for key in ('valid', 'unscored', 'mean_latency_seconds', 'valid_record_tokens',
                *(('p1', 'p2', 'avg_reward') if benchmark == 'bird-interact' else ('correct', 'submitted'))):
        if current[key] != row[key]:
            raise ValueError('The presented metric differs from its authoritative closed result.')
    return path


def reconstruct_rows(reconstruction):
    state = reconstruction['controller_state_snapshot']
    if (reconstruction['original_r1_restored'] or state['state'] != 'closed'
            or state['finished'] != 134 or state['remaining_unscheduled']):
        raise ValueError('The independent reconstruction must be closed, never relabeled as recovered R1.')
    outcomes = reconstruction['outcomes']
    if len(outcomes) != 134 or len({(row['backend'], row['task_id']) for row in outcomes}) != 134:
        raise ValueError('One reconstruction outcome per agent/task is required.')
    result = {}
    for aggregate in reconstruction['by_backend']:
        backend = aggregate['backend']
        part = [row for row in outcomes if row['backend'] == backend]
        valid = [row for row in part if row['quality_valid']]
        if len(part) != 67 or any(row.get('model_calls', 0) > 20 for row in part):
            raise ValueError('Invalid fixed cohort or inference budget.')
        correct = sum(row['score']['correct'] for row in valid)
        submitted = sum(row['score']['submitted'] for row in valid)
        if (correct != aggregate['correct'] or submitted != aggregate['submitted']
                or len(valid) != aggregate['valid_outcomes']):
            raise ValueError('Reconstruction aggregate does not reconcile with task outcomes.')
        result[backend] = {'benchmark': 'spider2-dbt', 'model': 'gpt-5.6-terra', 'agent': backend,
            'run': 1, 'fixed_tasks': 67, 'valid': len(valid), 'unscored': 67 - len(valid),
            'correct': correct, 'submitted': submitted,
            'mean_latency_seconds': statistics.mean(row['elapsed_seconds'] for row in valid),
            'origin': 'independent_reconstruction_not_original_r1', 'quality_available': True}
    return result


def build():
    snapshot_path = ROOT / 'docs/extraction_resolution_six_groups_checkpoint02_20261108.json'
    baseline_path = BASE / 'latest_our_campaign_20261105/historical_cli_baselines_verified_20261107.json'
    reconstruction_path = EVIDENCE / 'gpt_spider_cli_reconstruction_closed_v2.json'
    snapshot, baseline, reconstruction = read(snapshot_path), read(baseline_path), read(reconstruction_path)
    if not report.evidence_digest_matches(baseline_path.read_bytes(), snapshot['historical_baseline_sha256']):
        raise ValueError('Historical baseline evidence changed.')
    if not report.evidence_digest_matches(reconstruction_path.read_bytes(), snapshot['amendment_sources'][reconstruction_path.name]):
        raise ValueError('The closed reconstruction differs from the amended report source.')
    replacements = reconstruct_rows(reconstruction)
    groups, displaced, sources = [], [], {str(path.relative_to(ROOT)): sha(path)
                                          for path in (snapshot_path, baseline_path, reconstruction_path)}
    for original in snapshot['groups']:
        benchmark, model = original['benchmark'], original['model']
        rows = []
        for saved in original['rounds']:
            path = verified_source(saved, benchmark, model)
            sources[str(path.relative_to(ROOT))] = sha(path)
            rows.append({**copy.deepcopy(saved), 'benchmark': benchmark, 'model': model,
                         'agent': 'our', 'origin': 'latest_our_frozen_run', 'quality_available': True})
        for saved in baseline['runs']:
            if (saved['benchmark'], saved['model']) != (benchmark, model):
                continue
            if benchmark == 'spider2-dbt' and model == 'gpt-5.6-terra' and saved['run'] == 1:
                if saved['quality_available']:
                    raise ValueError('Do not silently displace a scored original R1.')
                displaced.append(copy.deepcopy(saved))
                rows.append(copy.deepcopy(replacements[saved['agent']]))
            else:
                if not saved['quality_available']:
                    raise ValueError('An unavailable score cannot be silently filled with zero.')
                rows.append({**copy.deepcopy(saved), 'valid': saved.get('valid_tasks'),
                    'unscored': None if saved.get('valid_tasks') is None else saved['fixed_tasks'] - saved['valid_tasks'],
                    'origin': 'historical_cli_baseline'})
        identities = {(row['agent'], row['run']) for row in rows}
        if identities != {(agent, run) for agent in AGENTS for run in (1, 2, 3)} or len(rows) != 9:
            raise ValueError('Each of the six groups needs exactly three records per agent.')
        for row in rows:
            fixed = report.BENCHMARKS[benchmark]
            if row['fixed_tasks'] != fixed:
                raise ValueError('Fixed denominator changed.')
            if benchmark == 'bird-interact':
                if not 0 <= row['p2'] <= row['p1'] <= fixed:
                    raise ValueError('Invalid BIRD phase counts.')
            elif not 0 <= row['correct'] <= row['submitted'] <= fixed:
                raise ValueError('Invalid Spider correctness/submission counts.')
        groups.append({'benchmark': benchmark, 'model': model, 'records': rows})
    cc_audit_path = EVIDENCE / 'deepseek_spider_claude_code_audit_v1.json'
    cc_audit = read(cc_audit_path)
    ds_group = next(group for group in groups if (group['benchmark'], group['model']) ==
                    ('spider2-dbt', 'deepseek-v4-flash'))
    cc_rows = sorted((row for row in ds_group['records'] if row['agent'] == 'claude-code'), key=lambda row: row['run'])
    if [(row['correct'], row['submitted']) for row in cc_rows] != [
            (row['correct'], row['submitted']) for row in cc_audit['runs']]:
        raise ValueError('The DS Claude Code table disagrees with the score recount.')
    sources[str(cc_audit_path.relative_to(ROOT))] = sha(cc_audit_path)
    return {'status': 'existing_results_no_new_inference', 'model_calls': 0, 'groups': groups,
        'deepseek_spider_claude_code_verification': cc_audit,
        'displaced_but_not_restored_original_r1': displaced, 'sources_sha256': sources,
        'gpt_cycle_station_units_at_reconstruction_close': reconstruction['accounting']['model_cycle_debit'],
        'original_r1_restored': False}


def marked(rows):
    return any(row['origin'] == 'independent_reconstruction_not_original_r1' for row in rows)


def mean_cell(rows, benchmark):
    suffix = '†' if marked(rows) else ''
    latency = [row['mean_latency_seconds'] for row in rows if row.get('mean_latency_seconds') is not None]
    duration = f'{statistics.mean(latency):.1f} s' if latency else 'NR'
    if latency and len(latency) != 3:
        duration += f'（仅 {len(latency)} 轮）'
    if benchmark == 'bird-interact':
        text = (f"P1 **{statistics.mean(row['p1']/3 for row in rows):.1f}%**；"
                f"P2 **{statistics.mean(row['p2']/3 for row in rows):.1f}%**；"
                f"Reward {statistics.mean(row['avg_reward'] for row in rows):.3f}")
    else:
        text = f"准确率 **{statistics.mean(row['correct']/67*100 for row in rows):.1f}%**{suffix}"
    return text + '；Mean ' + duration


def cell(row, benchmark):
    if benchmark == 'bird-interact':
        text = f"P1 {row['p1']/3:.1f}%；P2 {row['p2']/3:.1f}%；Reward {row['avg_reward']:.3f}"
    else:
        text = f"{row['correct']}/67（{row['correct']/67*100:.1f}%）" + ('†' if marked([row]) else '')
        text += f"；提交 {row['submitted']}"
    latency = row.get('mean_latency_seconds')
    return text + ('；Mean NR' if latency is None else f'；Mean {latency:.1f} s')


def markdown(data):
    lines = ['# Extraction 最新实验结果：三模型、两种 Benchmark、三份运行记录', '',
        '整理日期：2026-11-08（香港时间）。本次只汇总已有结果，不发起模型调用。', '',
        '下表对比新版 Our 与 Claude Code/Codex，保留各轮结果、均值和波动范围。'
        '基线来源与可比性说明集中列在文末，不展开中间调试过程。', '',
        '## 汇总', '', '| Benchmark | 模型 | 新版 Our | Claude Code | Codex |', '|---|---|---|---|---|']
    for group in data['groups']:
        bench, model, rows = group['benchmark'], group['model'], group['records']
        values = []
        for agent in AGENTS:
            part = [row for row in rows if row['agent'] == agent]
            if bench == 'bird-interact':
                values.append(f"{statistics.mean(row['p1']/3 for row in part):.1f}% / {statistics.mean(row['p2']/3 for row in part):.1f}%")
            else:
                values.append(f"{statistics.mean(row['correct']/67*100 for row in part):.1f}%" + ('†' if marked(part) else ''))
        lines.append(f"| {'BIRD-Interact' if bench == 'bird-interact' else 'Spider2-DBT'} | {MODELS[model]} | " + ' | '.join(values) + ' |')
    lines += ['', 'BIRD 为三份记录的平均 P1 / P2；Spider 为平均全任务准确率。'
        '按当前记录，新版 Our 在六组均值上均较高，但不能据此断言所有单轮都更好，或完全排除环境差异的影响。', '',
        '† 该组基线包含补充测量，来源说明见文末附注。', '',
        '## 指标口径', '',
        '- BIRD 固定分母为 300；P1/P2 使用官方两阶段通过数，Reward 为累计 reward / 300。',
        '- Spider 固定分母为 67；正确数使用官方 DuckDB matcher，提交候选不等于答对。未评分项不从分母剔除，也不冒充已评分错误。',
        '- Mean 为对应结果记录的平均耗时，不是整批墙钟时间；NR 表示缺少可核实值。极差为三份结果的最大值减最小值，不是置信区间。',
        '- Our 使用 20 次实际求解模型调用上限。原始有效错误、协议失败和基础设施记录均保留；最近小试不拼入下表。', '']
    for number, group in enumerate(data['groups'], 1):
        bench, model, rows = group['benchmark'], group['model'], group['records']
        lines += [f"## {number}. {'BIRD-Interact' if bench == 'bird-interact' else 'Spider2-DBT'} × {MODELS[model]}", '',
                  '| Run | 新版 Our | Claude Code | Codex |', '|---|---|---|---|']
        for run in (1, 2, 3):
            parts = [next(row for row in rows if row['agent'] == agent and row['run'] == run) for agent in AGENTS]
            lines.append(f'| R{run} | ' + ' | '.join(cell(row, bench) for row in parts) + ' |')
        lines.append('| 三份记录均值 | ' + ' | '.join(mean_cell([row for row in rows if row['agent'] == agent], bench) for agent in AGENTS) + ' |')
        ranges = []
        for agent in AGENTS:
            part = [row for row in rows if row['agent'] == agent]
            if bench == 'bird-interact':
                values = '; '.join(f'{key.upper()} {(max(row[key] for row in part)-min(row[key] for row in part))/3:.1f} pp' for key in ('p1', 'p2'))
            else:
                values = f"准确率 {(max(row['correct'] for row in part)-min(row['correct'] for row in part))/67*100:.1f} pp"
            ranges.append(LABELS[agent] + '：' + values)
        lines += ['', '三份结果极差：' + '；'.join(ranges) + '。']
        our = sorted((row for row in rows if row['agent'] == 'our'), key=lambda row: row['run'])
        lines += ['', 'Our 各轮有效任务结果 / 未评分任务：' + '；'.join(f"R{row['run']} {row['valid']}/{row['unscored']}" for row in our) + '。', '']
    lines += ['## 附注：来源与可比性', '',
        'DeepSeek 的三轮是已有正式记录，可作为当前报告结果；BIRD 三轮中分别有 21/21/66 个结构化输出失败任务，'
        '它们仍在原成绩中，没有删除或以重试成功覆盖。历史 DS BIRD CC/Codex 的后两轮存在较短时限及大量超时，'
        '因此这部分差距不能全部解释为求解能力差异。按当前要求不再重跑旧版 DS。', '',
        'GPT Spider 的 CC/Codex R1 为补充测量，R2/R3 复用历史数据；原始 R1 文件未恢复。'
        '补测使用修正后的桥接/工具配置，因此不能称为完全同期同配置的三轮。两条基线各补测 67 项，'
        '各有 4 项官方参考数据缺口。只比较原 R2/R3 对应轮次时，Our 为 30.6%，CC 为 13.4%，Codex 为 14.9%。', '',
        'DeepSeek Spider 的 CC 已复核：R2 官方逐题评分为 16/67，R3 为 15/67，评分文件中无重复任务；'
        'R3 追加日志的重复项是基础设施失败后的恢复，没有在正确数中重复累加。R1 目前可访问的依据为历史汇总 16/67，'
        '尚未取得对应逐题评分；故三份记录均值为 23.4%，仅 R2/R3 可逐题核实部分为 23.1%。'
        'R2/R3 的候选通过率分别为 28.1% 和 27.8%，未被误作全任务准确率。', '',
        'Spider 允许新版 Our 复用合法的官方初始结果表，成绩不全等于重新生成 SQL 的能力。'
        'CLI 补测沿用编辑并物化的交付要求，不自动提交未修改的初始数据库；它与 Our 的交付机制并非完全同构。', '',
        '基线属于历史测量，不是与新版 Our 同期重测；少数未评分项及缺失时延仍保留。'
        'Claude Spider R2 的 Reddit 同一候选补评分为错误，未增加正确数；DS Spider R3 基础设施补跑后正确数仍为 17。', '',
        '## Token 与费用', '',
        '以下 token 是有效结果轨迹的报告字段，不覆盖所有失败尝试，也不替代账户计费日志。Cached 是 Input 的子集，不应再次相加。', '',
        '| Benchmark | 模型 | Run | Input | Output | Cached |', '|---|---|---|---:|---:|---:|']
    for group in data['groups']:
        for row in sorted((r for r in group['records'] if r['agent'] == 'our'), key=lambda r:r['run']):
            token = row['valid_record_tokens']
            lines.append(f"| {group['benchmark']} | {group['model']} | R{row['run']} | {token['input_tokens']:,} | {token['output_tokens']:,} | {token['cached_input_tokens']:,} |")
    lines += ['', f"GPT 在独立补测闭合时，原模型周期累计扣额为 {data['gpt_cycle_station_units_at_reconstruction_close']:.6f} 站点单位，"
        '包含此前两种 benchmark、失败尝试、诊断及本次基线补测，不是本次 134 项单独费用。', '',
        '已有成本记录无法可靠拆成六组 × 三个 agent 的独立实际美元账单，因此不填造成本对比。'
        '站点扣额不是已核实的美元现金支出，重叠周期不能相加，未知用量不能当作免费。', '',
        '## 可核对来源', '',
        '- [分组明细与来源 SHA256](extraction_latest_3models_2bench_3runs_20261108.json)',
        '- [此前完整证据检查点](extraction_resolution_six_groups_checkpoint02_20261108.md)',
        '- [GPT 独立补测官方结果](../packages/tableflow-bench/extraction/evaluation_artifacts/extraction_anomaly_resolution_20261108/gpt_spider_cli_reconstruction_closed_v2.json)',
        '- [历史基线核验结果](../packages/tableflow-bench/extraction/evaluation_artifacts/latest_our_campaign_20261105/historical_cli_baselines_verified_20261107.json)', '']
    lines += ['- [DeepSeek Spider Claude Code 逐项复核](../packages/tableflow-bench/extraction/evaluation_artifacts/extraction_anomaly_resolution_20261108/deepseek_spider_claude_code_audit_v1.json)', '']
    return '\n'.join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--refresh-existing', action='store_true', help='Refresh only this reader-facing report, never frozen result evidence.')
    args = parser.parse_args()
    output = args.output.resolve()
    if args.refresh_existing and output != ROOT / 'docs/extraction_latest_3models_2bench_3runs_20261108':
        raise ValueError('Refresh is restricted to the reader-facing report, not source artifacts.')
    if not args.refresh_existing and (output.with_suffix('.md').exists() or output.with_suffix('.json').exists()):
        raise ValueError('Use a new output instead of replacing a previous evidence cutoff.')
    data = build()
    output.parent.mkdir(parents=True, exist_ok=True)
    output.with_suffix('.md').write_text(markdown(data), encoding='utf-8')
    output.with_suffix('.json').write_text(json.dumps(data, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
    print(json.dumps({'groups': len(data['groups']), 'records': sum(len(g['records']) for g in data['groups']),
                      'model_calls': 0, 'output': str(output)}))


if __name__ == '__main__':
    main()
