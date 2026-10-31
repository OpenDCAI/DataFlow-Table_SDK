"""Inspect paired module results and their complete HTTP accounting, offline."""

import argparse
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import time


def read(path):
    for attempt in range(3):
        try:
            return json.loads(path.read_text(encoding='utf-8-sig'))
        except json.JSONDecodeError:
            if attempt == 2:
                raise
            time.sleep(0.05)  # A live trial may be finishing its summary write.


def atomic_text(path, value):
    temporary = path.with_name(path.name + f'.{os.getpid()}.tmp')
    temporary.write_text(value, encoding='utf-8')
    for attempt in range(3):
        try:
            temporary.replace(path)
            return
        except PermissionError:
            if attempt == 2:
                raise
            time.sleep(0.05)


def accounting(root):
    completed, starts, usage = {}, {}, Counter()
    for directory, records in (('usage-ledger', completed), ('attempt-starts', starts)):
        for folder in root.rglob(directory):
            for file in folder.glob('*.jsonl'):
                for line in file.read_text(encoding='utf-8').splitlines():
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    records[(str(folder.parent), event['attempt_id'])] = event
    for event in completed.values():
        values = event.get('usage') or {}
        usage['input'] += int(values.get('prompt_tokens') or values.get('input_tokens') or 0)
        usage['output'] += int(values.get('completion_tokens') or values.get('output_tokens') or 0)
        usage['cached_input'] += int((values.get('prompt_tokens_details') or {}).get('cached_tokens') or 0)
        usage['errors'] += int(event.get('http_status') != 200)
        usage['unknown_usage'] += int(not event.get('usage_known'))
    return {**usage, 'started': len(starts), 'completed': len(completed),
            'inflight_or_unfinished': len(starts.keys() - completed.keys()), 'estimated_cost_usd': None}


def paired_efficiency(rows):
    valid = {}
    for row in rows:
        if row['success'] is not None:
            valid.setdefault(row['task_id'], {})[row['profile']] = row
    tasks = {task for task, versions in valid.items() if set(versions) == {'control', 'enhanced'}}
    result = {}
    for profile in ('control', 'enhanced'):
        selected = [valid[task][profile] for task in sorted(tasks)]
        times = sorted(row['elapsed_seconds'] for row in selected)
        requests = [row['model_requests'] for row in selected if row.get('model_requests') is not None]
        usage = Counter()
        for row in selected:
            usage.update(row.get('tokens') or {})

        def percentile(fraction):
            if not times:
                return None
            position = (len(times) - 1) * fraction
            lower = int(position)
            upper = min(lower + 1, len(times) - 1)
            return times[lower] + (times[upper] - times[lower]) * (position - lower)

        result[profile] = {'tasks': len(selected),
            'mean_latency_seconds': sum(times) / len(times) if times else None,
            'p50_latency_seconds': percentile(0.5), 'p90_latency_seconds': percentile(0.9),
            'tasks_with_request_accounting': len(requests),
            'mean_model_requests': sum(requests) / len(requests) if requests else None,
            'tokens': dict(usage), 'tasks_with_token_accounting': sum(row.get('tokens') is not None for row in selected)}
    return result


def collect(run, continuations=(), *, allow_infra_recovery=False):
    config = read(run / 'controller_config.json')
    progress = read(run / 'progress.json')
    assignments = {job['id']: (job, run) for job in progress['jobs']}
    parts = [run]
    recovered, recovery_counts = [], Counter()
    common = ('root', 'control_source', 'enhanced_source', 'model', 'max_model_steps',
              'module_max_output_tokens', 'module_request_timeout_seconds',
              'module_plan_mode',
              'project_request_timeout_seconds', 'scorer_timeout_seconds', 'watchdog_seconds')
    for continuation in continuations:
        continued = read(continuation / 'controller_config.json')
        if any(config.get(key) != continued.get(key) for key in common):
            raise ValueError('Continuation changes the evaluated model/source/protocol')
        if not set(continued['task_ids']).issubset(config['task_ids']):
            raise ValueError('Continuation adds tasks outside the declared cohort')
        progress = read(continuation / 'progress.json')
        for job in progress['jobs']:
            if job['id'] not in assignments:
                raise ValueError('Continuation introduces an unknown task/profile')
            previous, base = assignments[job['id']]
            previous_summary = base / job['id'] / 'trial/summary.json'
            if previous['state'] == 'completed' or previous_summary.exists():
                old = read(previous_summary) if previous_summary.exists() else {}
                invalid_infra = (old.get('record', {}).get('error_class') == 'infra_failure'
                                 and old.get('score', {}).get('submitted') == 0)
                if not allow_infra_recovery or not invalid_infra:
                    raise ValueError('Refusing to replace a completed task/profile with a later attempt')
                recovery_counts[job['id']] += 1
                if recovery_counts[job['id']] > 1:
                    raise ValueError('Only one bounded infrastructure recovery per task/profile is allowed')
                recovered.append({'id': job['id'], 'original_run': str(base), 'recovery_run': str(continuation)})
            assignments[job['id']] = (job, continuation)
        parts.append(continuation)
    assigned = list(assignments.values())
    metrics = {profile: Counter(planned=len(config['task_ids'])) for profile in ('control', 'enhanced')}
    latency = {profile: [] for profile in metrics}
    rows, paired, failures = [], {}, []
    for job, base in assigned:
        profile, task_id = job['profile'], job['task_id']
        metric = metrics[profile]
        summary_file = base / job['id'] / 'trial/summary.json'
        if not summary_file.is_file():
            metric[job['state']] += 1
            if job['state'] in {'preflight_blocked', 'infra_watchdog', 'worker_error'}:
                failures.append({'task_id': task_id, 'profile': profile, 'reason': job['state']})
            continue
        data = read(summary_file)
        trial = read(summary_file.with_name('trial_config.json'))
        record = data['record']
        metadata = record['metadata']
        expected_entry = Path(trial['source_root']) / 'tableflow/extraction/extraction_entry.py'
        provenance = (Path(metadata.get('module_entry_file', '')) == expected_entry
                      and metadata.get('module_source_hashes') == trial['sources'])
        score_error = [r['error'] for r in data['score']['rows'] if r.get('error')]
        infra = record.get('error_class') == 'infra_failure'
        metric['completed'] += 1
        metric['module_reached'] += int(data['module_calls'] > 0)
        metric['module_not_reached_agent_failures'] += int(data['module_calls'] == 0 and record.get('error_class') == 'agent_failure')
        metric['module_call_attempts'] += data['module_calls']
        module_calls = metadata.get('extraction_module_calls') or []
        metric['successful_module_sql_calls'] += sum(bool(call.get('success')) for call in module_calls)
        metric['documented_module_calls'] += sum(bool(call.get('explicit_semantic_documentation')) for call in module_calls)
        local_edits = [event for call in module_calls for event in call.get('semantic_review_history') or []
                       if event.get('accepted') and event.get('model_calls') == 0]
        local_outcomes = Counter(event.get('outcome', 'unspecified') for event in local_edits)
        metric['accepted_zero_model_call_edits'] += len(local_edits)
        metric['submitted'] += data['score']['submitted']
        metric['scorer_errors'] += int(bool(score_error))
        metric['infra_failures'] += int(infra)
        metric['provenance_errors'] += int(not provenance)
        metric['agent_failures'] += int(record.get('error_class') == 'agent_failure')
        latency[profile].append(record['elapsed_seconds'])
        # Main task success must not improve by dropping valid agent failures
        # before the SQL module is reached. Component coverage is separate.
        eligible = not infra and not score_error and provenance
        success = data['score']['correct'] if eligible else None
        if eligible:
            metric['quality_evaluable'] += 1
            metric['module_evaluable'] += int(data['module_calls'] > 0)
            metric['correct'] += success
            paired.setdefault(task_id, {})[profile] = success
        rows.append({'task_id': task_id, 'profile': profile, 'success': success,
                     'module_calls': data['module_calls'], 'source_provenance_verified': provenance,
                     'submission_count': data['score']['submitted'], 'score_errors': score_error,
                     'successful_module_sql_calls': sum(bool(call.get('success')) for call in module_calls),
                     'accepted_zero_model_call_edits': len(local_edits),
                     'local_edit_outcomes': dict(local_outcomes),
                     'model_requests': (data.get('request_budget') or {}).get('used'),
                     'tokens': data.get('usage'),
                     'step_budget_exhausted': bool(metadata.get('step_budget_exhausted')),
                     'trial_directory': str(summary_file.parent.resolve()),
                     'error_class': record.get('error_class'), 'elapsed_seconds': record['elapsed_seconds']})
    deltas = Counter()
    for task_id, versions in paired.items():
        if set(versions) != {'control', 'enhanced'}:
            continue
        deltas['paired_tasks'] += 1
        if versions['enhanced'] > versions['control']:
            deltas['enhanced_only_correct'] += 1
        elif versions['control'] > versions['enhanced']:
            deltas['control_only_correct'] += 1
        else:
            deltas['both_correct' if versions['control'] else 'both_incorrect'] += 1
    for profile in metrics:
        metrics[profile]['mean_latency_seconds'] = sum(latency[profile]) / len(latency[profile]) if latency[profile] else None
    source_integrity = {}
    for profile, argument in [('control', 'control_source'), ('enhanced', 'enhanced_source')]:
        source = Path(config[argument])
        if not source.is_absolute():
            source = Path(__file__).resolve().parents[4] / source
        trials = [base / job['id'] / 'trial/trial_config.json' for job, base in assigned if job['profile'] == profile]
        trials = [path for path in trials if path.is_file()]
        expected = read(trials[0])['sources'] if trials else {}
        actual = {str(file.relative_to(source)): hashlib.sha256(file.read_bytes()).hexdigest()
                  for file in (source / 'tableflow/extraction').rglob('*.py')}
        source_integrity[profile] = actual == expected if expected else None
    last = parts[-1]
    stop = read(last / 'dispatch_stop.json') if (last / 'dispatch_stop.json').is_file() else None
    usage = Counter()
    for part in parts:
        usage.update({key: value for key, value in accounting(part).items() if key != 'estimated_cost_usd'})
    return {'checked_utc': datetime.now(timezone.utc).isoformat(), 'run_state': stop['state'] if stop else progress['state'],
            'run_parts': [str(part) for part in parts],
            'infrastructure_recoveries': recovered,
            'dispatcher_stop': stop,
            'metrics': {p: dict(v) for p, v in metrics.items()}, 'paired': dict(deltas),
            'paired_efficiency': paired_efficiency(rows),
            'rows': rows, 'resource_or_worker_failures': failures, 'usage': {**usage, 'estimated_cost_usd': None},
            'frozen_source_still_matches': source_integrity,
            'generalization_proven': False, 'historical_scores_comparable': False}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--continuation-run', type=Path, action='append', default=[],
                        help='Same-protocol continuation of unfinished jobs only; never overwrites completed results.')
    parser.add_argument('--allow-infra-recovery', action='store_true',
                        help='Allow one replacement of an unsubmitted infra_failure only; retain every attempt in accounting.')
    parser.add_argument('--all-attempts-root', type=Path)
    args = parser.parse_args()
    report = collect(args.run, args.continuation_run, allow_infra_recovery=args.allow_infra_recovery)
    if args.all_attempts_root:
        report['all_attempts_including_adaptation_pilots'] = accounting(args.all_attempts_root)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    atomic_text(args.output, json.dumps(report, indent=2, ensure_ascii=False))
    lines = ['# Spider2-DBT Module Generalization: Current Results', '',
             'New paired experiment, not a merge with historical agent scores. State: `' + report['run_state'] + '`.', '',
             '| Version | Planned | Complete | Module reached | Submitted | Correct | Scorer errors | Infra |',
             '| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |']
    for profile, values in report['metrics'].items():
        lines.append('| ' + profile + ' | ' + ' | '.join(str(values.get(key, 0)) for key in
            ('planned', 'completed', 'module_reached', 'submitted', 'correct', 'scorer_errors', 'infra_failures')) + ' |')
    if report['resource_or_worker_failures']:
        lines += ['', 'Queue completion does not mean every task received a valid score. Unscored assignments:', '',
                  '| Task | Profiles | Status |', '| --- | --- | --- |']
        grouped = {}
        for row in report['resource_or_worker_failures']:
            grouped.setdefault((row['task_id'], row['reason']), []).append(row['profile'])
        for (task, reason), profiles in sorted(grouped.items()):
            lines.append('| ' + task + ' | ' + ', '.join(sorted(profiles)) + ' | ' + reason + ' |')
    lines += ['', 'Correct counts refer to the current partial run. Unfinished/resource-blocked tasks are not silently '
              'classified as model errors. Scorer exceptions are not incorrect model answers.', '',
              'The main task metric includes valid agent failures before module use as unsuccessful pipeline tasks; '
              'module coverage is reported separately. While profiles finish different task sets, use paired outcomes '
              'rather than comparing their separate partial pass rates.', '',
              'Mechanism coverage (enabled options are not proof that a local rule fired):', '',
              '| Version | Module calls | Successful SQL calls | Calls with public documentation | Accepted zero-model-call edits |',
              '| --- | ---: | ---: | ---: | ---: |']
    for profile, values in report['metrics'].items():
        lines.append('| ' + profile + ' | ' + ' | '.join(str(values.get(key, 0)) for key in
            ('module_call_attempts', 'successful_module_sql_calls', 'documented_module_calls', 'accepted_zero_model_call_edits')) + ' |')
    lines += ['', 'Paired outcomes: `' + json.dumps(report['paired']) + '`.', '',
              'Efficiency on the same valid paired tasks only (not dissimilar partial cohorts):', '',
              '| Version | Paired tasks | Mean seconds | P50 seconds | P90 seconds | Mean model requests | Input tokens | Output tokens |',
              '| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |']
    for profile, values in report['paired_efficiency'].items():
        formatted = [f'{values[key]:.2f}' if values[key] is not None else 'unknown' for key in
                     ('mean_latency_seconds', 'p50_latency_seconds', 'p90_latency_seconds', 'mean_model_requests')]
        tokens = values['tokens']
        lines.append('| ' + profile + ' | ' + str(values['tasks']) + ' | ' + ' | '.join(formatted) + ' | '
                     + str(tokens.get('input', 'unknown')) + ' | ' + str(tokens.get('output', 'unknown')) + ' |')
    lines += ['', 'Paired token totals cover the selected final valid attempts only; the formal HTTP ledger below '
              'also retains superseded infrastructure attempts and unfinished requests. Cached input is a subset of input.', '',
              'Complete formal HTTP ledger: `' + json.dumps(report['usage']) + '`.', '',
              'USD cost is unknown because no verified gateway price is configured. Cached input is included in input.', '',
              'A generalization conclusion requires the completed comparison and error analysis; it is not yet established.']
    atomic_text(args.output.with_suffix('.md'), '\n'.join(lines) + '\n')
    print(json.dumps({key: value for key, value in report.items() if key not in {'rows', 'resource_or_worker_failures'}}))


if __name__ == '__main__':
    main()
