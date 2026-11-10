"""Offline provenance, budget, SQL-artifact and official-rescore audit."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT / 'packages/tableflow-bench/extraction/src'))


def read(path):
    return json.loads(path.read_text(encoding='utf-8'))


def audit_trial(trial, *, root, rescore=False):
    from extraction.spider2_dbt.module_adapter import physical_sql
    from extraction.spider2_dbt.score import score_submission_isolated

    summary, config = read(trial / 'summary.json'), read(trial / 'trial_config.json')
    record = summary['record']
    metadata = record['metadata']
    violations = []
    expected_entry = str(Path(config['source_root']) / 'tableflow/extraction/extraction_entry.py')
    if metadata.get('module_entry_file') != expected_entry or metadata.get('module_source_hashes') != config['sources']:
        violations.append('runtime_source_provenance_mismatch')
    actual = {str(file.relative_to(Path(config['source_root']))): hashlib.sha256(file.read_bytes()).hexdigest()
              for file in (Path(config['source_root']) / 'tableflow/extraction').rglob('*.py')}
    if actual != config['sources']:
        violations.append('frozen_product_files_changed')
    events, starts = {}, set()
    for file in (trial / 'usage-ledger').glob('*.jsonl'):
        for line in file.read_text(encoding='utf-8').splitlines():
            event = json.loads(line)
            events[event['attempt_id']] = event
    for file in (trial / 'attempt-starts').glob('*.jsonl'):
        starts.update(json.loads(line)['attempt_id'] for line in file.read_text(encoding='utf-8').splitlines())
    if len(starts) > config['shared_model_request_limit']:
        violations.append('request_budget_exceeded')
    if starts != events.keys():
        violations.append('unfinished_or_unmatched_attempt')
    if any(event.get('requested_model') != config['model'] for event in events.values()):
        violations.append('requested_model_changed')
    policy = config.get('module_generation_policy')
    if policy:
        cap = policy['effective_max_output_tokens']
        native = [event for event in events.values() if event.get('max_tokens') == cap]
        overrides_file = trial / 'transport-overrides.jsonl'
        overrides = [json.loads(line) for line in overrides_file.read_text(encoding='utf-8').splitlines()] if overrides_file.is_file() else []
        if len(native) != len(overrides) or any(row['effective_max_tokens'] != cap for row in overrides):
            violations.append('native_generation_transport_accounting_mismatch')
        if any(event.get('max_tokens') == 1200 for event in events.values()) and cap != 1200:
            violations.append('lightweight_generation_cap_was_not_overridden')
    reported = sorted({event.get('reported_model') for event in events.values() if event.get('reported_model')})
    if reported and reported != [config['model']]:
        violations.append('reported_model_differs_from_requested')
    last_writes = {}
    calls = metadata.get('extraction_module_calls') or []
    component_unavailable = (not calls and not summary['score']['submitted']
                             and record.get('error_class') in {'infra_failure', 'agent_failure'})
    if not calls and not component_unavailable:
        violations.append('module_not_reached')
    for call in calls:
        if call['entry_file'] != expected_entry:
            violations.append('module_call_used_wrong_entry')
        if any(row.get('roundtrip_mismatches') != 0 for row in call['source_bridge']):
            violations.append('source_roundtrip_failed')
        if call.get('success'):
            last_writes[call['model_path']] = call
    artifacts = []
    for path, call in last_writes.items():
        bindings = {}
        for row in call['source_bridge']:
            if 'schema' in row:
                bindings[row['alias']] = (row['schema'], row['table'])
            else:
                reader = {'.csv': 'read_csv_auto', '.parquet': 'read_parquet', '.json': 'read_json_auto'}[Path(row['public_file']).suffix.lower()]
                bindings[row['alias']] = ('file:' + reader, row['public_file'])
        expected_sql = physical_sql(call['last_sql'], bindings)
        artifact = trial / 'module-artifacts/sql' / path
        if not artifact.is_file() or artifact.read_text(encoding='utf-8') != expected_sql:
            violations.append('module_sql_artifact_mismatch:' + path)
        else:
            artifacts.append({'path': path, 'sha256': hashlib.sha256(artifact.read_bytes()).hexdigest()})
    rescored = None
    if rescore and summary['score']['submitted']:
        previous = os.environ.get('SPIDER2_DBT_SCORER_THREADS')
        try:
            policy = config.get('scorer_policy') or {}
            if policy.get('duckdb_connection_threads'):
                os.environ['SPIDER2_DBT_SCORER_THREADS'] = str(policy['duckdb_connection_threads'])
            else:
                os.environ.pop('SPIDER2_DBT_SCORER_THREADS', None)
            rescored = score_submission_isolated(spider2_dbt_root=root, submission_dir=trial / 'submission',
                                                candidate_timeout_seconds=config.get('scorer_timeout_seconds', 45))
        finally:
            if previous is None:
                os.environ.pop('SPIDER2_DBT_SCORER_THREADS', None)
            else:
                os.environ['SPIDER2_DBT_SCORER_THREADS'] = previous
        if rescored['rows'] != summary['score']['rows']:
            violations.append('official_rescore_differs')
    return {'task_id': config['task_id'], 'profile': config['profile'], 'violations': violations,
            'module_invoked': bool(calls),
            'component_unavailable_reason': record.get('error_class') if component_unavailable else None,
            'model_requests': len(starts), 'module_call_attempts': len(calls), 'sql_artifacts': artifacts,
            'requested_model': config['model'], 'reported_models': reported, 'official_rescore': rescored}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run', type=Path, required=True)
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--rescore', action='store_true')
    args = parser.parse_args()
    rows = [audit_trial(file.parent, root=args.root, rescore=args.rescore)
            for file in sorted(args.run.glob('*/trial/summary.json'))]
    report = {'model_calls_made_by_audit': 0, 'audited': len(rows),
              'violations': sum(bool(row['violations']) for row in rows), 'rows': rows}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding='utf-8')
    print(json.dumps(report, ensure_ascii=False))
    if report['violations']:
        raise SystemExit(1)


if __name__ == '__main__':
    main()
