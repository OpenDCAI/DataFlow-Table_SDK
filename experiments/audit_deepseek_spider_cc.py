"""Recount archived official scores without inference or claiming a new scorer execution."""

import argparse
from collections import defaultdict
import hashlib
import json
from pathlib import Path
import re
import subprocess

ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT / 'packages/tableflow-bench/extraction/evaluation_artifacts'


def verified_blob(source):
    if not re.fullmatch(r'[0-9a-f]{40}', source['blob']):
        raise ValueError('Only an explicit Git object identity is accepted.')
    body = subprocess.check_output(['git', 'cat-file', 'blob', source['blob']], cwd=ROOT)
    if hashlib.sha256(body).hexdigest() != source['sha256']:
        raise ValueError('The archived source differs from its recorded hash.')
    return body


def audit():
    file = BASE / 'latest_our_campaign_20261105/historical_cli_baselines_verified_20261107.json'
    baseline = json.loads(file.read_bytes())
    sources = baseline['verified_git_sources']
    summary_source = next(source for source in sources if source['path'].endswith('deepseek_r1_20260927/deepseek_r1_summary.json'))
    summary = json.loads(verified_blob(summary_source))['spider2_dbt']['agents']['claude-code']
    rows = [{'run': 1, 'submitted': summary['delivered'], 'correct': summary['correct'],
             'fixed_tasks': 67, 'fixed_cohort_accuracy': summary['correct'] / 67,
             'task_level_score_verified': False, 'evidence_level': 'archived_summary_only',
             'source': summary_source}]
    for run in (2, 3):
        prefix = f'packages/tableflow-bench/extraction/results/spider2_dbt_deepseek_formal_r{run}_harness20_20260927/'
        scorer_source = next(source for source in sources if source['path'] == prefix + 'official_score_claude-code.json')
        record_source = next(source for source in sources if source['path'] == prefix + 'deepseek-v4-flash/replicate-01/claude-code.jsonl')
        score = json.loads(verified_blob(scorer_source))
        records = [json.loads(line) for line in verified_blob(record_source).splitlines() if line.strip()]
        by_task = defaultdict(list)
        for record in records:
            if record['backend'] != 'claude-code' or record['model'] != 'deepseek-v4-flash':
                raise ValueError('Wrong model or backend in archived records.')
            by_task[record['task_id']].append(record)
        scored_ids = [item['instance_id'] for item in score['rows']]
        correct = [item['instance_id'] for item in score['rows'] if item['score'] == 1]
        if (len(by_task) != 67 or len(scored_ids) != len(set(scored_ids))
                or not set(scored_ids) <= by_task.keys() or len(scored_ids) != score['submitted']
                or len(correct) != score['correct']
                or any(item.get('error') for item in score['rows'] if item['score'] == 1)):
            raise ValueError('Official counts, task identities or successful-score evidence do not reconcile.')
        duplicates = {task: [record['error_class'] for record in observations]
                      for task, observations in by_task.items() if len(observations) > 1}
        if any(error not in {'infra_failure', 'cleanup_failure'}
               for errors in duplicates.values() for error in errors[:-1]):
            raise ValueError('A repeated valid outcome needs a separate selection-policy review.')
        rows.append({'run': run, 'fixed_tasks': 67, 'submitted': len(scored_ids), 'correct': len(correct),
            'fixed_cohort_accuracy': len(correct) / 67,
            'candidate_accuracy_not_report_denominator': len(correct) / len(scored_ids),
            'task_level_score_verified': True, 'evidence_level': 'archived_official_task_scores_recounted',
            'raw_record_count': len(records), 'unique_recorded_tasks': len(by_task),
            'score_error_count': sum(bool(item.get('error')) for item in score['rows']),
            'correct_task_ids': correct, 'duplicate_record_error_classes': duplicates,
            'reported_step_budget_max': max((record['metadata'].get('model_step_budget') or {}).get('used', 0)
                                            for record in records),
            'official_score_source': scorer_source, 'run_record_source': record_source})
    if [(row['submitted'], row['correct']) for row in rows] != [(57, 16), (57, 16), (54, 15)]:
        raise ValueError('The published comparison needs correction; do not quietly change it here.')
    return {'kind': 'archived_deepseek_spider_claude_code_score_audit', 'model_calls': 0,
        'scorer_reexecuted': False, 'runs': rows,
        'reported_three_record_mean': sum(row['correct'] for row in rows) / 201,
        'task_level_verified_r2_r3_mean': sum(row['correct'] for row in rows[1:]) / 134,
        'all_three_rounds_task_level_verified': False,
        'interpretation': 'R2/R3 are recounted from unique official score rows, not submission rates or '
            'JSONL line counts. R1 remains summary-level evidence in the accessible archive. '
            'The original candidate databases were not rescored and no model was called.'}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists():
        raise ValueError('Use a fresh evidence cutoff.')
    result = audit()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2) + '\n', encoding='utf-8')
    print(json.dumps({'rows': [(r['run'], r['correct'], r['submitted']) for r in result['runs']],
                      'reported_mean': result['reported_three_record_mean'],
                      'task_level_verified_mean': result['task_level_verified_r2_r3_mean'], 'model_calls': 0}))
