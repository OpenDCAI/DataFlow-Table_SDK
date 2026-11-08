"""Apply evidenced scoring amendments while keeping original runs and missing R1 distinct."""

import argparse
import copy
import hashlib
import json
from pathlib import Path

import report_latest_our_campaign as report

ROOT = Path(__file__).resolve().parents[1]
ARTIFACTS = ROOT / 'packages/tableflow-bench/extraction/evaluation_artifacts'
EVIDENCE = ARTIFACTS / 'extraction_anomaly_resolution_20261108'


def read(path):
    return json.loads(path.read_bytes())


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def export_reddit():
    original = ARTIFACTS / 'latest_our_campaign_20261105/claude_spider_r2_closed_20261106.json'
    checkpoint = read(EVIDENCE / 'checkpoint_v1.json')['offline_scoring_amendment']
    trial = ROOT / 'runs/latest_our_claude_repeats_20261105/replicate-02/spider/reddit001__enhanced/trial'
    summary_path = trial / 'summary.json'
    candidate = trial / 'submission/reddit001/reddit.duckdb'
    score_path = ROOT / 'runs/extraction_anomaly_resolution_20261108/claude_r2_reddit_offline_rescore01.json'
    paths = {'original_export': original, 'original_trial_summary': summary_path,
             'candidate_database': candidate, 'offline_score': score_path}
    if any(not report.evidence_digest_matches(path.read_bytes(), checkpoint['evidence_sha256'][key])
           for key, path in paths.items()):
        raise ValueError('The verified offline rescoring inputs changed.')
    old, summary, score = read(original), read(summary_path), read(score_path)
    if (old['valid_outcomes'] != 59 or old['submitted'] != 55 or old['correct'] != 23
            or old['unscored'].get('scorer') != ['reddit001']
            or score['submitted'] != 1 or score['correct'] != 0
            or score['rows'] != [{'instance_id': 'reddit001', 'score': 0, 'error': None}]):
        raise ValueError('The scoring amendment is not the single retained wrong Reddit candidate.')
    data = copy.deepcopy(old)
    record = summary['record']
    data.update(valid_outcomes=60, submitted=56)
    data['unscored'].pop('scorer')
    data['latency_valid_only'] = {'mean': (old['latency_valid_only']['mean'] * 59 + record['elapsed_seconds']) / 60,
                                 'p50': None, 'p90': None}
    for key in ('input_tokens', 'output_tokens', 'cached_input_tokens'):
        data['valid_record_tokens'][key] += record[key]
    data['offline_scoring_amendment'] = {'new_model_calls': 0, 'candidate_changed': False,
        'source_sha256': {key: sha(path) for key, path in paths.items()},
        'correct_unchanged': True, 'latency_quantiles_not_recomputed': True,
        'scope': 'Same retained candidate, original official scorer, one previously unscored wrong outcome.'}
    if any(row['task_id'] == 'reddit001' for row in data['task_evidence']):
        raise ValueError('The original unscored candidate cannot already be counted as valid.')
    data['task_evidence'].append({'task_id': 'reddit001', 'score': 0, 'submitted': 1,
        'summary_sha256': sha(summary_path), 'official_rescore_sha256': sha(score_path),
        'original_trial_score_not_used': True, 'model_requests': summary['request_budget']['used'],
        'zero_model_input_reuse': False})
    if len(data['task_evidence']) != data['valid_outcomes']:
        raise ValueError('Every amended valid task needs its own original or rescoring evidence.')
    destination = EVIDENCE / 'claude_spider_r2_offline_rescored_v2.json'
    if destination.exists():
        if read(destination) != data:
            raise ValueError('Never replace a different published scoring amendment.')
    else:
        destination.write_text(json.dumps(data, indent=2) + '\n', encoding='utf-8')
    return destination


def build(output):
    if output.with_suffix('.md').exists() or output.with_suffix('.json').exists():
        raise ValueError('Preserve earlier report cutoffs.')
    amended = export_reddit()
    overrides = {'spider2-dbt::claude-sonnet-5::2': amended,
                 'spider2-dbt::deepseek-v4-flash::3': EVIDENCE / 'ds_spider_r3_recovery_closed_v1.json'}
    current = report.build(ARTIFACTS / 'latest_our_campaign_20261105', require_complete=True, overrides=overrides)
    reconstruction_path = EVIDENCE / 'gpt_spider_cli_reconstruction_closed_v2.json'
    reconstruction = read(reconstruction_path)
    if (reconstruction['original_r1_restored'] or reconstruction['controller_state_snapshot']['state'] != 'closed'
            or any(row['closed_attempts'] != 67 or row['not_yet_closed'] for row in reconstruction['by_backend'])):
        raise ValueError('Only a closed, explicitly independent reconstruction can supplement missing R1.')
    current['status'] = 'checkpoint_with_unresolved_anomalies'
    current['independent_baseline_reconstruction'] = reconstruction
    current['amendment_sources'] = {path.name: sha(path) for path in [amended, reconstruction_path,
        EVIDENCE / 'ds_spider_r3_recovery_closed_v1.json', EVIDENCE / 'offline_audit_v2.json']}
    debit = reconstruction['accounting']['model_cycle_debit']
    current['resolution_notes'] = [
        'This is an amended evidence checkpoint, not goal completion. Original frozen artifacts are unchanged. '
        'Claude Spider R2 now has60 valid/56 submitted/23 correct after one zero-model re-score; '
        'DS Spider R3 has61 valid/39 submitted/17 correct after the finite infrastructure recovery.',
        'The GPT Spider reconstruction is reported separately from the historical R2/R3 baseline mean; '
        'it is not substituted into the missing historical R1 slot. Its Codex automatic-review calls '
        'consume the same20 actual-call cap. CLI unchanged starting databases are not auto-submitted, '
        'whereas Our separately permits declared provided-input reuse; this limits causal comparison.',
        f'At its closing cutoff, the original GPT model-cycle debit is **{debit:.6f} station units**, '
        'including failed/superseded work and diagnostics, not a fresh allowance. '
        'Older account cutoffs below are historical snapshots and must not be added to this total.',
        'DS BIRD structured-format failures remain21/21/66 tasks across the frozen rounds. '
        'Historical DS CLI R3 local timeouts are294/300 (CC) and274/300 (Codex), with shorter '
        'decision deadlines than R1. These scores cannot establish capability differences alone. '
        'Independent small checks have not established a population-wide remedy.',
        'Four repeated Spider reference-input cases remain externally unscoreable. Other runtime, '
        'transport and resource cases are not silently converted to valid wrong answers. '
        'Six affected public projects passed zero-inference compatibility/resource preflights; '
        'those preflights do not count as correct answers or completed model tasks.',
    ]
    baseline = read(ARTIFACTS / 'latest_our_campaign_20261105/historical_cli_baselines_verified_20261107.json')
    current['historical_baseline_sha256'] = sha(ARTIFACTS / 'latest_our_campaign_20261105/historical_cli_baselines_verified_20261107.json')
    output.parent.mkdir(parents=True, exist_ok=True)
    output.with_suffix('.json').write_text(json.dumps(current, indent=2) + '\n', encoding='utf-8')
    output.with_suffix('.md').write_text(report.markdown(current, baseline), encoding='utf-8')
    print(json.dumps({'groups': len(current['groups']), 'closed_original_units': current['closed_units'],
                      'status': current['status'], 'model_calls': 0, 'output': str(output)}))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    build(args.output.resolve())
