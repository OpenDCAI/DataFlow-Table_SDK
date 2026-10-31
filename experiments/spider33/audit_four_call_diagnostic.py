"""Seal and replay saved SQL offline; never modify original diagnostic reports."""

import hashlib
import json
from pathlib import Path
import sys
from unittest.mock import patch
import zipfile

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).parent))
import diagnose_four_calls as probe


def main():
    output = ROOT / 'runs/spider33_20261022/four_call_diagnostic_r1'
    destination = output / 'offline_replay_audit.json'
    if destination.exists():
        raise SystemExit('Audit already exists; never overwrite.')
    original = json.loads((output / 'report.json').read_text(encoding='utf-8'))
    hashes = json.loads((output / 'runtime_lock.json').read_text(encoding='utf-8'))
    if not original['runtime_unchanged'] or original['request_budget']['cell'] is not None:
        raise ValueError('Diagnostic must be terminal before audit.')
    for name, expected in hashes.items():
        if hashlib.sha256((ROOT / name).read_bytes()).hexdigest() != expected:
            raise ValueError('Runtime changed before seal: ' + name)
    archive = output / 'terminal_runtime_evidence.zip'
    if not archive.exists():
        with zipfile.ZipFile(archive, 'x', zipfile.ZIP_DEFLATED) as bundle:
            for name in hashes:
                bundle.write(ROOT / name, Path(name).as_posix())
    with zipfile.ZipFile(archive) as bundle:
        assert all(hashlib.sha256(bundle.read(Path(name).as_posix())).hexdigest() == value for name, value in hashes.items())

    sys.path[:0] = [str(ROOT / 'src'), str(ROOT / 'packages/tableflow-bench/extraction/src')]
    journal = probe.load('offline_four_journal', probe.SCRIPTS / 'run_extraction_baseline.py')
    journal.activate_source_root(str(output / 'frozen_source'))
    from extraction.spider2_dbt.module_adapter import export_sources
    from extraction.spider2_dbt.module_context import logical_dependency_context
    from extraction.spider2_dbt.public_inputs import build_public_input_plan
    from tableflow.extraction.core.logical_inputs import prepare_logical_inputs, inline_logical_inputs
    from tableflow.extraction.core.native_engine import execute_native_sql
    import duckdb

    starts = [json.loads(line) for file in (output / 'attempt-starts').glob('*.jsonl')
              for line in file.read_text(encoding='utf-8').splitlines()]
    ends = [json.loads(line) for file in (output / 'usage-ledger').glob('*.jsonl')
            for line in file.read_text(encoding='utf-8').splitlines()]
    assert len(starts) == len(ends) == original['request_budget']['used'] == 4
    assert {r['attempt_id'] for r in starts} == {r['attempt_id'] for r in ends}
    assert all(value == 1 for value in original['request_budget']['per_cell'].values())
    report = {'model_calls': 0, 'original_upstream_requests': 4,
        'original_reports_modified': False, 'official_scores_modified': False,
        'official_accuracy': None, 'not_a_fresh_project_agent_run': True,
        'runtime_files_archived': len(hashes), 'archive_sha256': hashlib.sha256(archive.read_bytes()).hexdigest(),
        'observed_account_delta_usd': original['observed_account_delta_usd'],
        'remaining_account_usd': original['remaining_account_usd'],
        'provider_input_tokens': sum(int((r.get('usage') or {}).get('prompt_tokens') or 0) for r in ends),
        'provider_output_tokens': sum(int((r.get('usage') or {}).get('completion_tokens') or 0) for r in ends),
        'http_errors': sum(r.get('http_status') != 200 for r in ends),
        'unknown_usage': sum(not r.get('usage_known') for r in ends), 'rows': []}
    benchmark = ROOT / 'external/spider2-upstream/spider2-dbt'
    with patch('requests.sessions.Session.request', side_effect=AssertionError('Offline audit forbids network')):
        for task, model_path, trial_path in probe.CASES:
            decisions = [json.loads(line)['decision'] for line in
                (ROOT / trial_path / 'module-artifacts/project_decisions.jsonl').read_text(encoding='utf-8').splitlines()]
            proposal = next(row['arguments']['content'] for row in decisions if row['action'] == 'write_file'
                and row['arguments'].get('path', '').replace('\\', '/') == model_path)
            expected = next(row for row in original['manifest']['cases'] if row['task'] == task)['proposal_sha256']
            assert hashlib.sha256(proposal.encode()).hexdigest() == expected
            workspace = benchmark / 'examples' / task
            specs, bindings, _ = export_sources(workspace, output / task / 'physical_inputs')
            context = logical_dependency_context(workspace, proposal, bindings, cli_vars={})
            plan = build_public_input_plan(proposal, bindings, context)
            assert plan['status'] == 'ready'
            prepared = prepare_logical_inputs(specs, plan['definitions'], plan['requested_inputs'],
                cache_directory=output / task / 'logical_inputs', timeout_seconds=60)
            assert prepared['status'] == 'prepared'
            for arm in ('all', 'logical'):
                cell = task + '__' + arm
                raw = json.loads((output / cell / 'report.json').read_text(encoding='utf-8'))
                inputs = prepared['preferred_datasources'] if arm == 'logical' else specs
                frame = execute_native_sql(inputs, raw['sql'])
                frame.to_parquet(output / cell / 'replayed_candidate.parquet', index=False)
                result = {'cell': cell, 'saved_sql_execution_success': True,
                    'rows': len(frame), 'columns': list(frame.columns),
                    'original_postprocessing_error': raw.get('error') if not raw['success'] else None,
                    'original_report_sha256': hashlib.sha256((output / cell / 'report.json').read_bytes()).hexdigest(),
                    'null_counts': {str(c): int(frame[c].isna().sum()) for c in frame.columns},
                    'original_latency_seconds': raw['elapsed_seconds']}
                if arm == 'logical':
                    expanded = execute_native_sql(specs, inline_logical_inputs(raw['sql'],
                        prepared.get('prepared_definitions') or []))
                    with duckdb.connect(config={'threads': '1'}) as db:
                        db.register('prepared', frame)
                        db.register('expanded', expanded)
                        mismatch = db.execute('SELECT count(*) FROM ((SELECT * FROM prepared EXCEPT ALL SELECT * FROM '
                            'expanded) UNION ALL (SELECT * FROM expanded EXCEPT ALL SELECT * FROM prepared)) x').fetchone()[0]
                    result['expansion_bag_mismatches'] = mismatch
                report['rows'].append(result)

        # Post-hoc scope check only; never feeds counts/columns to generation.
        gold_path = benchmark / 'evaluation_suite/gold/tickit002/tickit.duckdb'
        with duckdb.connect(str(gold_path), read_only=True, config={'threads': '1'}) as db:
            cursor = db.execute('SELECT * FROM fct_listings LIMIT 0')
            columns = [column[0] for column in cursor.description]
            count = db.execute('SELECT count(*) FROM fct_listings').fetchone()[0]
        report['tickit_posthoc_reference'] = {'rows': count, 'columns': columns,
            'official_task_score': None, 'reason': 'Only one of two required task models was generated.'}
        for row in report['rows']:
            if row['cell'].startswith('tickit002'):
                row['posthoc_row_count_matches'] = row['rows'] == count
                row['posthoc_missing_reference_columns'] = [c for c in columns if c not in row['columns']]
    probe.write(destination, report)
    print(json.dumps({key: report[key] for key in ('model_calls', 'original_upstream_requests',
        'runtime_files_archived', 'observed_account_delta_usd', 'provider_input_tokens', 'provider_output_tokens')}))
    for row in report['rows']:
        print(json.dumps({key: row.get(key) for key in ('cell', 'saved_sql_execution_success', 'rows',
            'expansion_bag_mismatches', 'posthoc_row_count_matches', 'posthoc_missing_reference_columns')}))


if __name__ == '__main__':
    main()
