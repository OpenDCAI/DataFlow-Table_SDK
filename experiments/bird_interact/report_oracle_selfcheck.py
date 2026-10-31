"""Summarize reference-only checks without altering benchmark scores."""

import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path

from report_comparison import read_jsonl_snapshot
from runtime_common import now, write


def phase_failure_kind(message):
    value = message.lower()
    if '[exec_err_flg]' in value:
        if 'syntax error' in value:
            return 'reference_sql_syntax_error'
        if 'timed out' in value:
            return 'reference_sql_execution_timeout'
        return 'reference_sql_execution_error'
    if 'your sql is not correct' in value:
        return 'official_comparator_rejected_reference_cause_unresolved'
    return 'other_official_reference_rejection'


def summarize(plan, records):
    ids = plan['task_ids']
    if len(ids) not in (2, 300) or len(ids) != len(set(ids)):
        raise ValueError('Invalid fixed oracle manifest')
    seen, phases, failures = set(), {
        number: Counter(attempted=0, passed=0, rejected=0, not_attempted=0) for number in (1, 2)
    }, []
    for record in records:
        task = record['task_id']
        if task in seen or task not in ids:
            raise ValueError('Duplicate or foreign oracle outcome')
        seen.add(task)
        submissions = record.get('submissions', [])
        if len(submissions) > 2 or (len(submissions) == 2 and not submissions[0].get('passed')):
            raise ValueError('Unexpected oracle phase sequence')
        task_failures = []
        for number in (1, 2):
            if len(submissions) < number:
                phases[number]['not_attempted'] += 1
                continue
            response = submissions[number - 1]
            if type(response.get('passed')) is not bool:
                raise ValueError('Official response lacks an explicit verdict')
            phases[number]['attempted'] += 1
            if response['passed']:
                phases[number]['passed'] += 1
            else:
                kind = phase_failure_kind(str(response.get('message') or ''))
                phases[number]['rejected'] += 1
                phases[number][kind] += 1
                task_failures.append({'phase': number, 'kind': kind, 'official_response': response})
        if record.get('error') or record.get('cleanup_error') or task_failures:
            failures.append({'task_id': task, 'phases': task_failures, 'runtime_error': record.get('error'),
                             'cleanup_error': record.get('cleanup_error')})
    return {'expected_cases': len(ids), 'completed_cases': len(records),
            'both_phases_passed': sum(len(r.get('submissions', [])) == 2 and
                                     all(x['passed'] for x in r['submissions']) for r in records),
            'phase_counts': {f'p{n}': dict(counts) for n, counts in phases.items()},
            'reference_failure_cases': len(failures), 'failures': failures,
            'not_yet_checked': [task for task in ids if task not in seen],
            'runtime_errors': sum(bool(r.get('error')) for r in records),
            'cleanup_errors': sum(bool(r.get('cleanup_error')) for r in records)}


def main(source, output, require_complete=False):
    if output.exists() or output.resolve().is_relative_to(source.resolve()):
        raise ValueError('Use a fresh output outside the oracle directory')
    plan_bytes = (source / 'plan.json').read_bytes()
    record_bytes = (source / 'records.jsonl').read_bytes()
    progress_bytes = (source / 'progress.json').read_bytes()
    plan, progress = json.loads(plan_bytes), json.loads(progress_bytes)
    records, partial = read_jsonl_snapshot(record_bytes)
    result = summarize(plan, records)
    if require_complete and (progress.get('state') != 'finished' or partial or result['not_yet_checked']):
        raise ValueError('Full oracle check is not yet complete')
    denied = (source / 'model_call_denied.jsonl').exists()
    result.update(time_utc=now(), official_reference_selfcheck_only=True, scored_agent_tasks=0,
                  model_requests_by_report=0, source_declared_model_calls=plan['real_model_calls'],
                  source_state=progress.get('state'), model_entrypoint_was_attempted=denied,
                  complete=not result['not_yet_checked'] and not partial and progress.get('state') == 'finished',
                  journal_incomplete_tail_ignored=partial,
                  limits='Reference self-match checks executability and this scorer path, not alignment with natural-language intent. No agent result is changed.')
    output.mkdir(parents=True)
    for name, data in [('plan.snapshot.json', plan_bytes), ('records.snapshot.jsonl', record_bytes),
                       ('progress.snapshot.json', progress_bytes)]:
        (output / name).write_bytes(data)
    result['snapshot_sha256'] = {name: hashlib.sha256(data).hexdigest() for name, data in
        [('plan', plan_bytes), ('records', record_bytes), ('progress', progress_bytes)]}
    write(output / 'report.json', result)
    print(json.dumps({key: result[key] for key in ('complete', 'completed_cases', 'both_phases_passed',
          'reference_failure_cases', 'runtime_errors', 'cleanup_errors', 'model_requests_by_report')}))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--require-complete', action='store_true')
    args = parser.parse_args()
    main(args.source.resolve(), args.output.resolve(), args.require_complete)
