"""Report candidate ablation evidence without selecting historical best answers."""

from collections import Counter
import json
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
OUTPUT = ROOT / 'runs/spider33_20261022'


def queue_is_terminal(progress):
    if progress.get('workers_active') != 0:
        return False
    if progress.get('state') in {'completed', 'circuit_stopped', 'interrupted', 'failed'}:
        return True
    return bool(progress.get('jobs')) and all(
        job['state'] not in {'queued', 'running'} for job in progress['jobs'])


def build(output=OUTPUT):
    manifest = json.loads((output / 'experiment_manifest.json').read_text(encoding='utf-8'))
    tasks = manifest['pilot_tasks']
    rows, totals = [], {'control': Counter(), 'enhanced': Counter()}
    for path in sorted((output / 'pilot').glob('*/trial/summary.json')):
        summary = json.loads(path.read_text(encoding='utf-8'))
        profile = summary['profile']
        record = summary['record']
        calls = record.get('metadata', {}).get('extraction_module_calls') or []
        decisions = [r for call in calls for r in call.get('candidate_selection_history') or []]
        row = {'task_id': summary['task_id'], 'profile': profile,
               'correct': summary['score']['correct'], 'submitted': summary['score']['submitted'],
               'score_errors': [r['error'] for r in summary['score']['rows'] if r.get('error')],
               'agent_error': record.get('error_class'), 'requests': summary['request_budget']['used'],
               'seconds': record['elapsed_seconds'], 'usage': summary['usage'],
               'usage_unknown_requests': summary['unknown_usage'], 'http_errors': summary['errors'],
               'module_calls': len(calls), 'candidate_decisions': decisions}
        rows.append(row)
        totals[profile].update({'completed': 1, 'correct': row['correct'], 'submitted': row['submitted'],
            'requests': row['requests'], 'candidate_comparisons': len(decisions),
            'alternative_selections': sum(d.get('selected') == 'alternative' for d in decisions),
            'input_tokens': row['usage'].get('input', 0), 'output_tokens': row['usage'].get('output', 0),
            'unknown_usage': row['usage_unknown_requests'], 'http_errors': row['http_errors']})
    pairs = {}
    for row in rows:
        pairs.setdefault(row['task_id'], {})[row['profile']] = row
    complete = len(rows) == 2 * len(tasks) and set(pairs) == set(tasks) and all(len(pair) == 2 for pair in pairs.values())
    treatment_only, regressions = [], []
    for task, pair in pairs.items():
        if len(pair) < 2:
            continue
        c, t = pair['control']['correct'], pair['enhanced']['correct']
        if t and not c:
            treatment_only.append(task)
        if c and not t:
            regressions.append(task)
    result = {'complete': complete, 'cohort': len(tasks), 'totals': totals, 'rows': rows,
              'treatment_only_correct': treatment_only, 'control_only_correct': regressions,
              'target_33_percent_verified': False, 'historical_answers_merged': False,
              'full_run_automatically_authorized': False}
    progress_file = output / 'pilot/progress.json'
    if progress_file.exists():
        progress = json.loads(progress_file.read_text(encoding='utf-8'))
        terminal = queue_is_terminal(progress)
        result['queue_terminal'] = terminal
        result['queue_state'] = progress.get('state')
        result['unstarted_jobs'] = [job['id'] for job in progress.get('jobs', [])
                                   if terminal and job['state'] == 'queued']
        result['terminal_failures'] = [job for job in progress.get('jobs', [])
                                       if job['state'] not in {'queued', 'running', 'completed'}]
    else:
        terminal = False
    account = output / 'pilot_accounting.json'
    if account.exists():
        result['accounting'] = json.loads(account.read_text(encoding='utf-8'))
    if complete:
        valid = all(not r['score_errors'] and r['agent_error'] != 'infra_failure' for r in rows)
        result['next_action'] = ('review_before_expansion' if valid and treatment_only and not regressions
                                 else 'do_not_expand_revise_or_drop_candidate_policy')
    else:
        result['next_action'] = ('inspect_terminal_failure_no_auto_retry' if terminal else
                                 'wait_for_live_pilot_or_inspect_terminal_failure')
    (output / 'pilot_report.json').write_text(json.dumps(result, indent=2), encoding='utf-8')
    return result


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run', type=Path, default=OUTPUT)
    report = build(parser.parse_args().run)
    print(json.dumps({key: report[key] for key in (
        'complete', 'totals', 'treatment_only_correct', 'control_only_correct', 'next_action')}))
