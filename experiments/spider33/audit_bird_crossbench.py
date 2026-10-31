"""Source-backed observable failures in archived BIRD traces; no model or DB use."""

import argparse
from collections import Counter, defaultdict
from datetime import datetime, timezone
import hashlib
import json
import logging
from pathlib import Path
import re
import zipfile

import sqlglot

ROOT = Path(__file__).resolve().parents[2]
ARCHIVE_COMMIT = '4188f1fa363fa3dfd8a6365337a1c4e8588a227a'


def digest(data):
    return hashlib.sha256(data).hexdigest()


def latest_valid(rows, task_ids):
    expected = set(task_ids)
    if len(expected) != len(task_ids):
        raise ValueError('Duplicate manifest identities.')
    selected = {}
    for row in rows:
        if row['task_id'] not in expected:
            raise ValueError('Unexpected task outside the fixed manifest.')
        if row.get('error_class') != 'infra_failure':
            selected[row['task_id']] = row
    if set(selected) != expected:
        raise ValueError('Archive does not cover every manifest task with a non-infra record.')
    return [selected[task] for task in task_ids]


def sql_identity(sql):
    if not str(sql or '').strip():
        return None
    try:
        # Preserve literals and identifiers. This is conservative duplication,
        # not a test of SQL semantic equivalence or answer correctness.
        text = ';'.join(tree.sql(dialect='postgres', pretty=False)
                        for tree in sqlglot.parse(str(sql), read='postgres') if tree)
    except sqlglot.errors.ParseError:
        text = str(sql).strip()
    return digest(text.encode())


def execution_error_kind(message):
    text = str(message).lower()
    if 'only select queries allowed' in text:
        return 'tool_readonly_boundary'
    if any(value in text for value in ('does not exist', 'invalid reference to from-clause')):
        if 'operator does not exist' in text or 'function round(' in text:
            return 'type_or_dialect'
        return 'schema_function_or_binding'
    if any(value in text for value in ('must appear in the group by', 'aggregate function',
                                      'window function', 'invalid union', 'syntax error')):
        return 'sql_structure'
    if any(value in text for value in ('invalid input value for enum', 'cannot cast', 'out of range')):
        return 'type_or_dialect'
    if any(value in text for value in ('already exists', 'duplicate key', 'violates', 'depend on',
                                      'cannot use subquery in column generation')):
        return 'state_or_ddl_constraint'
    return 'other_execution_error'


def analyze_task(row):
    signals = Counter()
    errors = Counter()
    failed_sql = defaultdict(set)
    reads = Counter()
    submissions = 0
    for action in row.get('actions') or []:
        name, phase = action.get('action'), action.get('phase')
        response = action.get('response') or {}
        if not isinstance(response, dict):
            continue
        arguments = action.get('arguments') or {}
        identity = sql_identity(arguments.get('sql') or arguments.get('text')) if name == 'submit_sql' else None
        if name == 'execute_sql' and response.get('success') is False:
            signals['execute_error'] += 1
            errors[execution_error_kind(response.get('error'))] += 1
        if name == 'submit_sql':
            submissions += 1
            if identity and identity in failed_sql[phase]:
                signals['resubmission_of_previously_rejected_sql'] += 1
            if response.get('passed') is False:
                signals['rejected_submission'] += 1
                message = str(response.get('message') or '')
                if '[exec_err_flg]' in message:
                    signals['submission_execution_error'] += 1
                    errors[execution_error_kind(message)] += 1
                else:
                    signals['generic_rejection_without_diagnostic_cause'] += 1
                if identity:
                    failed_sql[phase].add(identity)
        if name in {'get_schema', 'get_all_column_meanings', 'get_all_knowledge_definitions',
                    'get_all_external_knowledge_names', 'get_column_meaning', 'get_knowledge_definition'}:
            reads[(phase, name, json.dumps(arguments, sort_keys=True))] += 1
    signals['repeated_same_phase_evidence_read'] = sum(max(0, count - 1) for count in reads.values())
    if not submissions:
        signals['no_submission'] += 1
    if 'budget exhausted' in str(row.get('error') or '').lower():
        signals['budget_exhausted'] += 1
    outcome = ('phase2_passed' if row.get('phase2_passed') else
               'phase1_only' if row.get('phase1_passed') else
               'phase1_failed_with_agent_failure' if row.get('error_class') == 'agent_failure' else
               'phase1_failed_without_agent_failure')
    return {'task_id': row['task_id'], 'outcome': outcome, 'p1': bool(row.get('phase1_passed')),
            'p2': bool(row.get('phase2_passed')), 'error_class': row.get('error_class'),
            'submission_count': submissions, 'signals': dict(+signals), 'execution_error_types': dict(errors)}


def audit(archive):
    with zipfile.ZipFile(archive) as handle:
        member = next(name for name in handle.namelist() if name.endswith('/our.jsonl'))
        manifest_member = next(name for name in handle.namelist() if name.endswith('seed20260823.json'))
        trace_bytes, manifest_bytes = handle.read(member), handle.read(manifest_member)
    rows = [json.loads(line) for line in trace_bytes.splitlines() if line.strip()]
    manifest = json.loads(manifest_bytes)
    selected = latest_valid(rows, manifest['task_ids'])
    tasks = [analyze_task(row) for row in selected]
    signals = Counter(key for task in tasks for key in task['signals'])
    events = Counter()
    errors = Counter()
    for task in tasks:
        events.update(task['signals'])
        errors.update(task['execution_error_types'])
    return {'created_utc': datetime.now(timezone.utc).isoformat(), 'model_calls': 0,
        'source': {'git_commit': ARCHIVE_COMMIT, 'archive': str(archive),
                   'archive_sha256': digest(archive.read_bytes()), 'trace_member': member,
                   'trace_sha256': digest(trace_bytes), 'manifest_sha256': digest(manifest_bytes)},
        'aggregation': 'Last non-infra record per manifest task; all append attempts preserved in archive.',
        'raw_attempt_records': len(rows), 'fixed_denominator': len(tasks),
        'phase1_passed': sum(task['p1'] for task in tasks), 'phase2_passed': sum(task['p2'] for task in tasks),
        'outcomes_exclusive': dict(Counter(task['outcome'] for task in tasks)),
        'signal_task_counts_overlapping': dict(signals), 'signal_event_counts': dict(events),
        'execution_error_events_by_type': dict(errors), 'tasks': tasks,
        'interpretation_limits': [
            'Historical analysis, not a fresh BIRD score or test of the current product version.',
            'Generic scorer rejection does not identify a business-semantic root cause.',
            'Execution errors can precede a successful repair; signal counts are not final failed-task counts.',
            'Read-only execution boundary errors do not imply that write tasks should be dropped.',
            'Repeated evidence reads can be intentional after database mutation; no automatic suppression.',
            'SQL identities preserve literals and are only a lower bound on repeated equivalent submissions.',
            'No reference SQL or scorer outcome may enter the agent-facing evidence.']}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--archive', type=Path, default=ROOT / 'runs/spider33_20261025/bird_crossbench_sources_r1.zip')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    from unittest.mock import patch
    logging.getLogger('sqlglot').setLevel(logging.ERROR)
    with patch('requests.sessions.Session.request', side_effect=AssertionError('Offline BIRD audit forbids HTTP')):
        report = audit(args.archive)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
    print(json.dumps({key: report[key] for key in ('model_calls', 'raw_attempt_records', 'fixed_denominator',
        'phase1_passed', 'phase2_passed', 'outcomes_exclusive', 'signal_task_counts_overlapping',
        'execution_error_events_by_type')}))


if __name__ == '__main__':
    main()
