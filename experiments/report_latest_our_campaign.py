"""Read public closed artifacts only; never start inference or query the gateway."""

import argparse
import hashlib
import json
import statistics
from pathlib import Path


MODELS = ('claude-sonnet-5', 'gpt-5.6-terra', 'deepseek-v4-flash')
BENCHMARKS = {'bird-interact': 300, 'spider2-dbt': 67}
CLAUDE_COMMIT = 'e1448945df3e7cf77dc806ee43e7e16a5432475e'
DS_COMMIT = '3102a594ca8ce755b448aa5add74ed4dbe6c2956'


def evidence_digest_matches(raw, expected):
    # Git's Windows checkout can change line endings, never evidence content.
    lf = raw.replace(b'\r\n', b'\n')
    return expected in {hashlib.sha256(value).hexdigest() for value in
                        (raw, lf, lf.replace(b'\n', b'\r\n'))}


def source_path(root, benchmark, model, run):
    if model == MODELS[0] and run == 1:
        return root.parent / 'latest_our_claude_r1_20261101/summary.json'
    bench = 'bird' if benchmark == 'bird-interact' else 'spider'
    if model == MODELS[0]:
        name = f'claude_{bench}_r{run}_closed_20261106.json'
    elif model == MODELS[1]:
        date = '20261106' if bench == 'spider' and run == 1 else '20261107'
        name = f'gpt_{bench}_r{run}_closed_{date}.json'
    else:
        # Explicit repaired-profile names exclude all superseded DS outcomes.
        name = f'deepseek_repaired_{bench}_r{run}_closed_20261107.json'
    return root / name


def read_closed(path, benchmark, model, run):
    raw = path.read_bytes()
    data = json.loads(raw)
    assert data['status'].startswith('closed'), f'Not closed: {path}'
    assert data['model'] == model and data['agent'] == 'our'
    assert data['replicate'] == run
    fixed = BENCHMARKS[benchmark]
    first_claude = model == MODELS[0] and run == 1
    if first_claude:
        assert data['measured_product_commit'] == CLAUDE_COMMIT
        data = data['bird' if fixed == 300 else 'spider']
        valid = data['valid_tasks']
        latency = data['mean_latency_seconds']
        tokens = {key: data[key] for key in
                  ('input_tokens', 'output_tokens', 'cached_input_tokens')}
    else:
        assert data['fixed_tasks'] == fixed
        step_key = 'original_model_step_limit' if fixed == 300 else 'actual_agent_request_limit'
        assert data[step_key] == 20
        valid = data['valid_outcomes']
        latency = (data['valid_only_mean_latency_seconds'] if fixed == 300
                   else data['latency_valid_only']['mean'])
        tokens = data['valid_only_tokens' if fixed == 300 else 'valid_record_tokens']
        if model == MODELS[2]:
            profile = data['explicit_product_profile']
            assert profile['source_commit'] == DS_COMMIT
            assert profile['old_valid_results_used'] == 0
    assert 0 <= valid <= fixed and latency >= 0
    row = {'run': run, 'fixed_tasks': fixed, 'valid': valid,
           'unscored': fixed - valid, 'mean_latency_seconds': latency,
           'valid_record_tokens': tokens,
           'source_file': path.name, 'source_sha256': hashlib.sha256(raw).hexdigest(),
           'source_lf_sha256': hashlib.sha256(raw.replace(b'\r\n', b'\n')).hexdigest()}
    if fixed == 300:
        reward = data['reward'] if first_claude else data['reward_sum']
        assert 0 <= data['p2'] <= data['p1'] <= valid
        row.update(p1=data['p1'], p2=data['p2'], avg_reward=reward / fixed)
    else:
        assert 0 <= data['correct'] <= data['submitted'] <= valid
        mechanisms = data['correct_mechanisms']
        assert sum(mechanisms.values()) == data['correct']
        row.update(correct=data['correct'], submitted=data['submitted'],
                   accuracy=data['correct'] / fixed, correct_mechanisms=mechanisms)
    return row


def describe(values):
    return {'mean': statistics.mean(values), 'minimum': min(values),
            'maximum': max(values), 'range': max(values) - min(values)}


def verified_summary(path):
    raw = path.read_bytes()
    data = json.loads(raw)

    def check_sources(value):
        if isinstance(value, dict):
            for ref in value.get('sources', []):
                assert evidence_digest_matches((path.parent / ref['file']).read_bytes(), ref['sha256'])
            for child in value.values():
                check_sources(child)
        elif isinstance(value, list):
            for child in value:
                check_sources(child)

    check_sources(data)
    return {'file': path.name, 'sha256': hashlib.sha256(raw).hexdigest(),
            'lf_sha256': hashlib.sha256(raw.replace(b'\r\n', b'\n')).hexdigest(), 'data': data}


def aggregate(rows, benchmark):
    if not rows:
        return {}
    fields = ('p1', 'p2', 'avg_reward', 'mean_latency_seconds') if benchmark == 'bird-interact' else (
        'correct', 'submitted', 'accuracy', 'mean_latency_seconds')
    result = {key: describe([row[key] for row in rows]) for key in fields}
    if benchmark == 'bird-interact':
        for key in ('p1', 'p2'):
            result[key + '_rate'] = describe([row[key] / 300 for row in rows])
    return result


def build(root, require_complete=False, overrides=None):
    overrides = overrides or {}
    allowed = {f'{benchmark}::{model}::{run}' for benchmark in BENCHMARKS
               for model in MODELS for run in (1, 2, 3)}
    if not isinstance(overrides, dict) or not set(overrides) <= allowed:
        raise ValueError('Overrides must identify existing benchmark/model/round units.')
    groups = []
    for benchmark in BENCHMARKS:
        for model in MODELS:
            rows, missing = [], []
            for run in (1, 2, 3):
                key = f'{benchmark}::{model}::{run}'
                path = Path(overrides[key]) if key in overrides else source_path(root, benchmark, model, run)
                if path.exists():
                    rows.append(read_closed(path, benchmark, model, run))
                else:
                    missing.append(run)
            groups.append({'benchmark': benchmark, 'model': model, 'agent': 'our',
                           'closed_rounds': len(rows), 'missing_rounds': missing,
                           'rounds': rows, 'statistics_over_closed_rounds': aggregate(rows, benchmark)})
    closed = sum(group['closed_rounds'] for group in groups)
    if require_complete and closed != 18:
        raise ValueError(f'Incomplete: {closed}/18 closed units; missing runs are not zeros.')
    accounting = []
    for name in ('gpt_3run_closed_summary_20261107.json', *(
            f'deepseek_repaired_r{run}_closed_summary_20261107.json' for run in (1, 2, 3))):
        path = root / name
        if path.exists():
            accounting.append(verified_summary(path))
    if require_complete and len(accounting) != 4:
        raise ValueError('Closed quality rows exist, but GPT/DS closing accounting summaries are missing.')
    return {'status': 'closed' if closed == 18 else 'incomplete', 'closed_units': closed,
            'expected_units': 18, 'model_calls_by_reporter': 0, 'groups': groups,
            'accounting_sources': accounting}


def fmt(value, digits=1):
    return 'NR' if value is None else f'{value:.{digits}f}'


def quality(row, benchmark):
    if benchmark == 'bird-interact':
        if not row.get('quality_available', True):
            return 'NR'
        return (f"P1 {row['p1']}/300 ({row['p1']/3:.1f}%); "
                f"P2 {row['p2']}/300 ({row['p2']/3:.1f}%); reward {row['avg_reward']:.4f}")
    if row.get('correct') is None:
        return 'NR (official score unavailable)'
    return f"{row['correct']}/67 ({row['correct']/67*100:.1f}%); submitted {row['submitted']}"


def markdown(report, baseline):
    text = ['# Latest Our: Three Models, Two Benchmarks', '',
            f"Status: **{report['status']}**, {report['closed_units']}/18 closed units. "
            'This offline report makes no model calls. Missing rounds are not zeros.', '',
            'Our uses 20 solver model requests/task. BIRD denominators are300; Spider denominators '
            'are67. Unscored tasks stay in the denominator and are disclosed separately. '
            'Latency and token columns cover valid results, not all attempts or queue wall time. '
            'Cached input is a subset, not additional input.', '',
            'Historical CLI results are not concurrent reruns. Historical last-noninfra selection, '
            'harness/gateway settings and current first-valid selection differ; no causal upgrade '
            'effect is inferred. GPT Spider CLI R1 scores are unavailable, not zero. '
            'Any independent reconstruction below is not the recovered original R1.', '']
    for index, group in enumerate(report['groups'], 1):
        bench, model = group['benchmark'], group['model']
        text += [f'## {index}. {bench} x {model}', '',
                 f"Closed independent rounds: {group['closed_rounds']}/3.", '',
                 '| Agent | Run | Quality | Valid / Unscored | Mean latency (s) |',
                 '|---|---|---|---|---|']
        for row in group['rounds']:
            text.append(f"| Latest Our | R{row['run']} | {quality(row, bench)} | "
                        f"{row['valid']} / {row['unscored']} | {fmt(row['mean_latency_seconds'])} |")
        for run in group['missing_rounds']:
            text.append(f'| Latest Our | R{run} | Pending: no closed artifact | NR | NR |')
        for agent in ('claude-code', 'codex'):
            rows = [row for row in baseline['runs'] if row['benchmark'] == bench
                    and row['model'] == model and row['agent'] == agent]
            assert len(rows) == 3
            for row in sorted(rows, key=lambda item: item['run']):
                valid = row.get('valid_tasks')
                coverage = 'NR / NR' if valid is None else f"{valid} / {row['fixed_tasks']-valid}"
                text.append(f"| Historical {agent} | R{row['run']} | {quality(row, bench)} | "
                            f"{coverage} | "
                            f"{fmt(row.get('mean_latency_seconds'))} |")
        reconstruction = report.get('independent_baseline_reconstruction')
        if reconstruction and bench == 'spider2-dbt' and model == MODELS[1]:
            for row in reconstruction['by_backend']:
                outcomes = [item for item in reconstruction['outcomes']
                            if item['backend'] == row['backend'] and item['quality_valid']]
                latency = statistics.mean(item['elapsed_seconds'] for item in outcomes)
                text.append(f"| Independent {row['backend']} | Reconstruction, not original R1 | "
                    f"{row['correct']}/67 ({row['correct']/67*100:.1f}%); submitted {row['submitted']} | "
                    f"{row['valid_outcomes']} / {row['unscored_closed']} | {latency:.1f} |")
        stats = group['statistics_over_closed_rounds']
        if stats:
            fields = ('p1_rate', 'p2_rate', 'avg_reward') if bench == 'bird-interact' else ('accuracy',)
            items = []
            for key in fields:
                multiplier = 100 if key.endswith('rate') or key == 'accuracy' else 1
                suffix = '%' if multiplier == 100 else ''
                digits = 1 if multiplier == 100 else 4
                stat = stats[key]
                items.append(f"{key}: {stat['mean']*multiplier:.{digits}f}{suffix} "
                             f"[{stat['minimum']*multiplier:.{digits}f}, "
                             f"{stat['maximum']*multiplier:.{digits}f}], "
                             f"range {stat['range']*multiplier:.{digits}f}" + (' pp' if multiplier == 100 else ''))
            latency = stats['mean_latency_seconds']
            items.append(f"mean latency {latency['mean']:.1f}s "
                         f"[{latency['minimum']:.1f}, {latency['maximum']:.1f}], "
                         f"range {latency['range']:.1f}s")
            text += ['', f"Our mean [min,max] over {group['closed_rounds']} closed rounds: " + '; '.join(items) + '.']
        for agent in ('claude-code', 'codex'):
            rows = [row for row in baseline['runs'] if row['benchmark'] == bench
                    and row['model'] == model and row['agent'] == agent
                    and row['quality_available']]
            if rows:
                if bench == 'bird-interact':
                    numbers = ('P1 ' + f"{statistics.mean(row['p1']/3 for row in rows):.1f}%" +
                               ', P2 ' + f"{statistics.mean(row['p2']/3 for row in rows):.1f}%")
                else:
                    numbers = f"accuracy {statistics.mean(row['correct']/67*100 for row in rows):.1f}%"
                text += ['', f'Historical {agent} quality mean over {len(rows)} scored rounds: {numbers}.']
        text += ['', '| Our run | Valid input tokens | Valid output tokens | Cached input subset |',
                 '|---|---|---|---|']
        for row in group['rounds']:
            t = row['valid_record_tokens']
            text.append(f"| R{row['run']} | {t['input_tokens']:,} | {t['output_tokens']:,} | "
                        f"{t['cached_input_tokens']:,} |")
        if bench == 'spider2-dbt':
            text += ['', '| Our run | Modeled SQL correct | Provided relations correct | Provided input correct |',
                     '|---|---|---|---|']
            for row in group['rounds']:
                m = row['correct_mechanisms']
                text.append(f"| R{row['run']} | {m['modeled_sql']} | "
                            f"{m['provided_relations_only']} | {m['provided_input_only']} |")
        text.append('')
    text += ['## Interpretation And Accounting', '',
             'Claude/GPT source: `' + CLAUDE_COMMIT + '`. Repaired DeepSeek source: `' + DS_COMMIT + '`. '
             'The latter adds shared output-protocol recovery and SQLGlot compatibility; old DS '
             'answers are excluded. Valid failed answers are never resampled. DS R1/R2/R3 admission '
             'circuit reviews did not change per-task inference. Resource guards differ across '
             'Claude Spider segments; see the closed artifacts.', '',
             'Spider scores include legal supplied-input/relations reuse and are not pure SQL '
             'reasoning scores. Zero-model reuse mechanisms are separated above. No hidden GT '
             'is used by the solver.', '',
             'All-attempt cost evidence is separate from valid-result tokens. Numeric station '
             'balance units are not verified cash USD. Do not sum overlapping BIRD/Spider branch '
             'account windows; do not treat unknown usage as free. Claude R1 separate mixed-benchmark '
             'cycle:67.480858; R2/R3 cycle:207.98754 (the November6 closed checkpoints). '
             'No per-benchmark or per-agent invoice is inferred.', '']
    for note in report.get('resolution_notes', []):
        text += [note, '']
    for source in report['accounting_sources']:
        data = source['data']
        if data['model'] == MODELS[1]:
            a = data['accounting']
            text += [f"GPT closed model-cycle debit: **{a['model_cycle_numeric_balance_debit']:.6f}**; "
                     f"{a['model_requests_and_receipts']} paired starts/receipts, "
                     f"{a['unknown_usage_receipts']} usage-unknown receipts. Source: `{source['file']}`.", '']
        else:
            a, ledger = data['accounting'], data['all_attempt_accounting']
            text += [f"DS R{data['replicate']} fresh-repeat debit: **{a['fresh_repeat_observed_numeric_debit']:.6f}**; "
                     f"original model-cycle debit **{a['model_cycle_debit_including_superseded_work']:.6f}** "
                     f"at `{a['closing_cutoff_utc']}`. All-attempt joint union: "
                     f"{ledger['starts']} starts / {ledger['receipts']} receipts, "
                     f"{ledger['unknown_usage']} usage-unknown receipts. Source: `{source['file']}`.", '']
    text += [
             'Every latest-Our row has its exact source filename and SHA256 in the companion JSON. '
             'LF-normalized source hashes also support Git/Linux verification; historical creation-byte '
             'references permit only LF/CRLF conversion, not content changes. Historical evidence: '
             '`historical_cli_baselines_verified_20261107.json` (56 verified Git blobs).', '']
    return '\n'.join(text)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--require-complete', action='store_true')
    args = parser.parse_args()
    report = build(args.root, args.require_complete)
    raw = (args.root / 'historical_cli_baselines_verified_20261107.json').read_bytes()
    baseline = json.loads(raw)
    assert baseline['model_calls_by_exporter'] == 0
    report['historical_baseline_sha256'] = hashlib.sha256(raw).hexdigest()
    rendered = markdown(report, baseline)
    for suffix in ('.json', '.md'):
        if args.output.with_suffix(suffix).exists():
            raise FileExistsError(args.output.with_suffix(suffix))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    # Refuse accidental replacement of an earlier public cutoff.
    with args.output.with_suffix('.json').open('x', encoding='utf-8') as stream:
        json.dump(report, stream, ensure_ascii=True, indent=2)
        stream.write('\n')
    with args.output.with_suffix('.md').open('x', encoding='utf-8') as stream:
        stream.write(rendered)
    print(json.dumps({'status': report['status'], 'closed_units': report['closed_units'],
                      'model_calls': 0, 'output': str(args.output)}))


if __name__ == '__main__':
    main()
