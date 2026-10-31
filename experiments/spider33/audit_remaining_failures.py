"""Public-only structural audit of replay failures; no gold data or model calls."""

from collections import Counter
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).parent))
from audit_action_budget import inspect_trial
from replay_provided_policy import read, digest, owned, write
import duckdb


def main():
    output = ROOT / 'runs/spider33_20261024/remaining_failure_audit_r1'
    if output.exists():
        raise ValueError('Fresh audit output required.')
    result_file = ROOT / 'runs/spider33_20261024/provided_cached_policy_replay_r1/report.json'
    formal_file = ROOT / 'runs/spider_generalization_20261021_teacher/formal_combined_report.json'
    public_file = ROOT / 'runs/spider33_20261023/provided_completion_eligibility_r1/eligibility_manifest.json'
    replay, formal, public = read(result_file), read(formal_file), read(public_file)
    previous = {row['task_id']: row for row in formal['rows'] if row['profile'] == 'enhanced'}
    declarations = {row['task_id']: row for row in public['tasks']}
    hashes = {str(file.relative_to(ROOT)): digest(file)
              for file in [result_file, formal_file, public_file, Path(__file__),
                           Path(__file__).with_name('audit_action_budget.py')]}
    rows = []
    for result in replay['rows']:
        if result['score'] != 0:
            continue
        task = result['task_id']
        trial = owned(Path(previous[task]['trial_directory']), ROOT / 'runs')
        summary_file = trial / 'summary.json'
        summary = read(summary_file)
        metadata = summary['record'].get('metadata') or {}
        calls = metadata.get('extraction_module_calls') or []
        action_audit = inspect_trial(summary_file)
        source_bridges = [item for call in calls for item in call.get('source_bridge') or []]
        unavailable = sorted({name for call in calls for name in call.get('unavailable_public_sources') or []})
        row = {'task_id': task, 'state': result['state'],
            'error_class': summary['record'].get('error_class'),
            'requests': summary['request_budget']['used'], 'limit': summary['request_budget']['limit'],
            'step_budget_exhausted': action_audit['budget_exhausted'],
            'module_calls': len(calls),
            'module_calls_failed': sum(call.get('success') is False for call in calls),
            'module_calls_succeeded': sum(call.get('success') is True for call in calls),
            'module_call_outcome_unknown': sum(type(call.get('success')) is not bool for call in calls),
            'first_sql_write_request_position': (action_audit['first_sql_write'] or {}).get('http_requests_used_before_module'),
            'repeated_read_actions': action_audit['repeated_read_actions'],
            'unavailable_public_sources': unavailable,
            'bridge_checks': len(source_bridges),
            'bridge_mismatches_observed': sum(bool(item.get('roundtrip_mismatches')) for item in source_bridges),
            'bridge_check_results_unknown': sum('roundtrip_mismatches' not in item for item in source_bridges),
            'public_missing_model_inventory': [item['name'] for item in declarations[task]['missing_models']],
            'absent_publicly_declared_relations': None}
        if result['state'] == 'scored':
            database = owned(Path(result['candidate_path']), trial / 'submission')
            before = digest(database)
            with duckdb.connect(str(database), read_only=True,
                    config={'threads': '1', 'memory_limit': '256MB', 'enable_external_access': 'false'}) as connection:
                present = {name.casefold() for (name,) in connection.execute(
                    'SELECT table_name FROM information_schema.tables WHERE table_catalog=current_database()').fetchall()}
            row['absent_publicly_declared_relations'] = [name for name in row['public_missing_model_inventory']
                                                       if name.casefold() not in present]
            if digest(database) != before:
                raise ValueError('Saved candidate changed during catalog observation.')
            hashes[str(database.relative_to(ROOT))] = before
        hashes[str(summary_file.relative_to(ROOT))] = digest(summary_file)
        decision_file = trial / 'module-artifacts/project_decisions.jsonl'
        hashes[str(decision_file.relative_to(ROOT))] = digest(decision_file)
        rows.append(row)
    submitted = [row for row in rows if row['state'] == 'scored']
    unsubmitted = [row for row in rows if row['state'] == 'unsubmitted']
    if len(rows) != 41 or len(submitted) != 35 or len(unsubmitted) != 6:
        raise ValueError('Audit does not cover the complete replay failure set.')
    facts = {'remaining_failures': len(rows), 'submitted_incorrect': len(submitted),
        'unsubmitted': len(unsubmitted),
        'submitted_with_any_module_failure': sum(row['module_calls_failed'] > 0 for row in submitted),
        'submitted_all_module_calls_succeeded': sum(row['module_calls_succeeded'] == row['module_calls']
                                                  and row['module_calls'] > 0 for row in submitted),
        'submitted_at_step_budget': sum(row['step_budget_exhausted'] for row in submitted),
        'unsubmitted_at_step_budget': sum(row['step_budget_exhausted'] for row in unsubmitted),
        'unsubmitted_error_classes': dict(Counter(row['error_class'] for row in unsubmitted)),
        'tasks_with_observed_source_bridge_mismatch': sum(row['bridge_mismatches_observed'] > 0 for row in rows),
        'tasks_with_unknown_bridge_checks': sum(row['bridge_check_results_unknown'] > 0 for row in rows),
        'tasks_with_unavailable_public_sources': sum(bool(row['unavailable_public_sources']) for row in rows),
        'submitted_with_absent_publicly_declared_relations': sum(bool(row['absent_publicly_declared_relations'])
                                                                 for row in submitted)}
    if any(digest(ROOT / path) != fingerprint for path, fingerprint in hashes.items()):
        raise ValueError('Audit inputs or runtime changed.')
    output.mkdir(parents=True)
    write(output / 'report.json', {'model_calls': 0, 'api_cost_usd': 0, 'facts': facts,
        'scope': 'Structural facts from captured traces and read-only candidate catalogs, not semantic error diagnoses. '
                 'Declared model absence is not proof of a mandatory output. No gold SQL/data read or answer altered.',
        'historical_scores_modified': False, 'sources': hashes, 'rows': rows})
    print(json.dumps(facts))


if __name__ == '__main__':
    main()
