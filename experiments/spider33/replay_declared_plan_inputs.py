"""Zero-API, bounded execution of literal caller and generated SQL on the same inputs.

Only first module calls with complete verified boundary packets are eligible.
No gold/score labels are read, no SQL is repaired, and no old score is replaced.
"""

import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT / 'packages/tableflow-bench/extraction/src')]
from audit_literal_plan_candidates import inspect_call
from audit_repair_scope_bindings import text_parts


def read(path):
    return json.loads(path.read_text(encoding='utf-8'))


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')


def actual_schema(trial, packet):
    result = []
    for ledger in (trial / 'attempt-starts').glob('*.jsonl'):
        for line in ledger.read_text(encoding='utf-8').splitlines():
            event = json.loads(line)
            snapshot = event.get('request_snapshot') or {}
            if not snapshot.get('path'):
                continue
            path = (trial / snapshot['path']).resolve()
            if not path.is_relative_to(trial.resolve()) or sha(path) != snapshot['sha256']:
                raise ValueError('Captured native request is missing or changed.')
            request = read(path)
            for message in request.get('messages') or []:
                for text in text_parts(message.get('content')):
                    marker = 'Schema context JSON:\n'
                    if marker not in text or not text.startswith('Question:\n' + packet['question'] + '\n\n'):
                        continue
                    context, _ = json.JSONDecoder().raw_decode(text.split(marker, 1)[1])
                    if context.get('semantic_context') == packet['semantic_context']:
                        result.append(context['tables'])
    if not result:
        raise ValueError('No exact native request schema for the captured Entry packet.')
    signatures = {json.dumps(value, sort_keys=True) for value in result}
    if len(signatures) != 1:
        raise ValueError('Ambiguous runtime schema history; do not guess.')
    return result[0]


def shape(profiles):
    return {row['name'].casefold(): {'rows': row['rows'],
            'columns': [(col['name'], col.get('dtype')) for col in row['columns']]}
            for row in profiles}


def compare_recorded_schema(observed, expected, sql_types):
    """Permit only verified VARCHAR object/str display-label drift, not casts."""
    differences = []
    for name, row in observed.items():
        old = expected.get(name)
        if old is None or row['rows'] != old['rows'] or [c[0] for c in row['columns']] != [c[0] for c in old['columns']]:
            raise ValueError('Input population or schema identity differs from the recorded runtime.')
        for (column, new), (_, previous) in zip(row['columns'], old['columns']):
            if new == previous:
                continue
            if {new, previous} == {'str', 'object'} and sql_types.get((name, column)) == 'VARCHAR':
                differences.append({'input': name, 'column': column, 'current_label': new,
                                    'recorded_label': previous, 'verified_sql_type': 'VARCHAR'})
            else:
                raise ValueError('Non-equivalent dtype observation: ' + name + '.' + column + ': ' + str((new, previous)))
    return differences


def run_case(cohort, task_id, owned):
    from extraction.spider2_dbt.module_adapter import prepare_module_workspace, export_sources
    from extraction.spider2_dbt.preflight import load_tasks
    from extraction.spider2_dbt.resources import materialize_public_workspace
    from extraction.spider2_dbt.public_inputs import build_public_input_plan, compile_public_select, _root_variable_values
    from tableflow.extraction.core.logical_inputs import prepare_logical_inputs, _query
    from tableflow.extraction.core.declared_plan import prepare_declared_candidate, candidate_execution_evidence
    from tableflow.extraction.tools.core_tools import CoreToolContext
    from tableflow.extraction.core.native_engine import execute_native_sql
    import duckdb
    trial = cohort / 'cohort' / (task_id + '__enhanced') / 'trial'
    summary = read(trial / 'summary.json')
    call = summary['record']['metadata']['extraction_module_calls'][0]
    descriptor = inspect_call(trial, call)
    if descriptor['status'] != 'compiled':
        raise ValueError('First module call has no literal candidate.')
    packet = read(ROOT / descriptor['packet_path'])
    docs = json.loads(packet['semantic_context'])
    profile = actual_schema(trial, packet)
    config = read(trial / 'trial_config.json')
    benchmark = ROOT / 'external/spider2-upstream/spider2-dbt'
    public = benchmark / 'examples' / task_id
    for name, expected in config['public_input_hashes'].items():
        file = (public / name).resolve()
        if not file.is_relative_to(public.resolve()) or sha(file) != expected:
            raise ValueError('Original public inputs changed.')
    # A pre-module dbt execution could have changed intermediate values while
    # leaving row counts unchanged. Refuse that approximate historical replay.
    for line in (trial / 'module-artifacts/project_decisions.jsonl').read_text(encoding='utf-8').splitlines():
        decision = json.loads(line)['decision']
        if decision['action'] == 'run_dbt':
            raise ValueError('Unreconstructable dbt execution before first module call.')
        if decision['action'] == 'write_file' and str((decision.get('arguments') or {}).get('path', '')).endswith('.sql'):
            break
    task = next(task for task in load_tasks(benchmark / 'examples/spider2-dbt.jsonl') if task.instance_id == task_id)
    workspace = materialize_public_workspace(task, spider2_dbt_root=benchmark, workspace=owned / 'project')
    preparation = prepare_module_workspace(workspace)
    private_aliases = {row['relation_alias'] for row in preparation.get('raw_source_bindings', [])
                       if row.get('policy') == 'existing_raw_relation_introspectable_view'}
    sources, bindings, bridge = export_sources(workspace, owned / 'physical', owned_relation_aliases=private_aliases)
    if bridge != call['source_bridge']:
        raise ValueError('Public starting bridge differs from actual first-call bridge.')
    dependencies = docs.get('public_logical_model_context') or {}
    plan = build_public_input_plan(docs['untrusted_sql_proposal'], bindings, dependencies)
    if plan['status'] != 'ready' or plan['requested_inputs'] != call['input_scope'].get('requested_inputs'):
        raise ValueError('Actual primary input scope cannot be reconstructed exactly.')
    prepared = prepare_logical_inputs(sources, plan['definitions'], plan['requested_inputs'],
                                      cache_directory=owned / 'prepared', timeout_seconds=20)
    if prepared['status'] != 'prepared':
        raise ValueError('Primary logical inputs unavailable: ' + prepared['reason'])
    recorded = {row['name']: row for row in call['input_scope'].get('evidence', [])}
    for row in prepared['evidence']:
        previous = recorded.get(row['name'])
        if not previous or any(row.get(key) != previous.get(key) for key in ('rows', 'definition_sha256')):
            raise ValueError('Prepared primary input differs from captured definition/population.')
    specs = prepared['preferred_datasources']
    aliases = [row['name'] for row in specs]
    ctx = CoreToolContext(question=packet['question'], datasource_specs=specs,
        required_columns=packet['required_columns'], semantic_context=packet['semantic_context'])
    observed, expected = shape(ctx.schema_context['tables']), shape(profile)
    sql_types = {}
    database = next(workspace.glob('*.duckdb'))
    with duckdb.connect(str(database), read_only=True, config={'enable_external_access': 'false'}) as db:
        for spec in specs:
            alias = spec['name'].casefold()
            if spec['type'] == 'parquet':
                # Trusted prepared-file metadata, never candidate SQL or values.
                with duckdb.connect() as metadata_db:
                    columns = metadata_db.execute('DESCRIBE SELECT * FROM read_parquet(?)',
                        [spec['connection_config']['file_path']]).fetchall()
                sql_types.update({(alias, name): dtype for name, dtype, *_ in columns})
            elif spec['name'] in bindings:
                schema, table = bindings[spec['name']]
                columns = db.execute('SELECT column_name, data_type FROM information_schema.columns '
                    'WHERE table_schema=? AND table_name=? ORDER BY ordinal_position', [schema, table]).fetchall()
                sql_types.update({(alias, name): dtype for name, dtype in columns})
    dtype_labels = compare_recorded_schema(observed, expected, sql_types)
    declared = compile_public_select(docs['untrusted_sql_proposal'], bindings,
        dependencies.get('public_sources') or [], relation_variables=_root_variable_values(dependencies))
    candidate = prepare_declared_candidate(declared, available_inputs=aliases, required_columns=packet['required_columns'])
    if candidate['status'] != 'candidate':
        return {'status': 'candidate_refused', 'candidate': candidate}
    frames, executions = {}, {}
    for route, sql in [('declared', candidate['sql']), ('generated', call.get('last_sql'))]:
        if not sql:
            executions[route] = {'success': False, 'error': 'No saved generated SQL'}
            continue
        _, references = _query(sql)
        if set(references) - {name.casefold() for name in aliases}:
            executions[route] = {'success': False, 'error': 'Generated candidate uses unreconstructed optional inputs'}
            continue
        started = time.perf_counter()
        try:
            frame = execute_native_sql(specs, sql)
            frames[route] = frame
            executions[route] = {'success': True, 'seconds': time.perf_counter()-started,
                'observed_rows': len(frame), 'observed_columns': list(frame.columns),
                'missing_explicit_outputs': sorted(set(packet['required_columns']) - set(frame.columns))}
        except Exception as exc:
            executions[route] = {'success': False, 'seconds': time.perf_counter()-started, 'error': str(exc)[:500]}
    evidence = None
    if 'declared' in frames:
        frame = frames['declared']
        evidence = candidate_execution_evidence(candidate, source_profiles=ctx.schema_context['tables'],
            output_columns=list(frame.columns), output_row_count=len(frame),
            output_dtypes={name: str(dtype) for name, dtype in frame.dtypes.items()})
    equal = None
    if len(frames) == 2 and set(frames['declared'].columns) == set(frames['generated'].columns):
        with duckdb.connect(config={'threads': '1', 'enable_external_access': 'false'}) as db:
            db.register('left_result', frames['declared'])
            db.register('right_result', frames['generated'][list(frames['declared'].columns)])
            equal = not db.execute('SELECT EXISTS (SELECT * FROM ((SELECT * FROM left_result EXCEPT ALL '
                'SELECT * FROM right_result) UNION ALL (SELECT * FROM right_result EXCEPT ALL '
                'SELECT * FROM left_result)) differences)').fetchone()[0]
    from tableflow.extraction import ExtractionEntry
    entry = ExtractionEntry()
    fallback_calls = []
    class OfflineFallback:
        async def run(self, **kwargs):
            fallback_calls.append(kwargs['question'])
            return {'success': False, 'error': 'Offline probe does not call the model fallback.'}
    entry._build_agent = lambda _: OfflineFallback()
    started = time.perf_counter()
    product = entry.extract(question=packet['question'], datasource_specs=specs,
        semantic_context=packet['semantic_context'], required_columns=packet['required_columns'],
        declared_sql=declared)
    receipt = product.get('declared_plan_attempt') or {}
    product_probe = {'success': product.get('success', False), 'status': receipt.get('status'),
        'seconds': time.perf_counter() - started, 'fallback_requested': len(fallback_calls),
        'model_calls': 0, 'observed_rows': (product.get('query_result_data') or {}).get('row_count'),
        'scope': 'Actual Entry routing on verified inputs; fallback is recorded but not executed by any model.'}
    return {'status': 'executed_on_verified_inputs', 'input_hashes_verified': len(config['public_input_hashes']),
            'primary_input_definitions_and_schema_verified': True, 'candidate': candidate,
            'verified_text_dtype_label_differences': dtype_labels,
            'executions': executions, 'result_bags_equal_by_column_name': equal, 'execution_evidence': evidence,
            'actual_entry_probe': product_probe}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cohort', type=Path, required=True)
    parser.add_argument('--audit', type=Path)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--maximum-tasks', type=int, default=4)
    parser.add_argument('--worker-task')
    parser.add_argument('--owned', type=Path)
    args = parser.parse_args()
    output, cohort = args.output.resolve(), args.cohort.resolve()
    if not output.is_relative_to(ROOT / 'runs') or not cohort.is_relative_to(ROOT / 'runs'):
        raise SystemExit('Paths must stay in owned runs.')
    if args.worker_task:
        owned = args.owned.resolve()
        if not owned.is_relative_to(output.parent) or not owned.name.startswith('owned-plan-replay-'):
            raise SystemExit('Invalid scratch ownership.')
        with patch('requests.sessions.Session.request', side_effect=AssertionError('Offline execution forbids network')):
            try:
                result = run_case(cohort, args.worker_task, owned)
            except Exception as exc:
                result = {'status': 'replay_refused', 'error_type': type(exc).__name__, 'reason': str(exc)[:600]}
        write(output, {'task_id': args.worker_task, **result})
        return
    if output.exists() or args.audit is None or not 1 <= args.maximum_tasks <= 22:
        raise SystemExit('Fresh output and a small explicit replay cap required.')
    output.mkdir(parents=True)
    audited = read(args.audit)
    eligible = {row['task_id'] for row in audited['rows'] if row['status'] == 'compiled' and row['call_index'] == 0}
    public = ROOT / 'external/spider2-upstream/spider2-dbt/examples'
    tasks = sorted(eligible, key=lambda name: (sum(file.stat().st_size for file in (public/name).rglob('*') if file.is_file()), name))[:args.maximum_tasks]
    write(output / 'manifest.json', {'model_calls': 0, 'selection': 'Smallest public input bytes, never score labels',
        'task_ids': tasks, 'per_task_timeout_seconds': 120, 'paid_retries': False,
        'source_hashes': {str(path.relative_to(ROOT)): sha(path) for path in (Path(__file__),
            ROOT / 'src/tableflow/extraction/core/declared_plan.py')}})
    rows = []
    for task in tasks:
        report = output / (task + '.json')
        with tempfile.TemporaryDirectory(prefix='owned-plan-replay-', dir=output) as folder:
            owned = Path(folder).resolve()
            if not owned.is_relative_to(output):
                raise ValueError('Scratch directory escaped ownership before recursive cleanup.')
            try:
                process = subprocess.run([sys.executable, str(Path(__file__).resolve()), '--cohort', str(cohort),
                    '--worker-task', task, '--owned', str(owned), '--output', str(report)],
                    capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=120)
                row = read(report) if report.exists() else {'task_id': task, 'status': 'worker_failed',
                                                          'error': process.stderr[-800:]}
            except subprocess.TimeoutExpired:
                row = {'task_id': task, 'status': 'local_watchdog_120s'}
                write(report, row)
        rows.append(row)
        print(json.dumps({'task_id': task, 'status': row['status'], 'executions': row.get('executions')}), flush=True)
    result = {'model_calls': 0, 'model_cost_usd': 0, 'score_labels_read': False,
        'formal_scores_changed': False, 'whole_task_accuracy_verified': False,
        'statuses': dict(Counter(row['status'] for row in rows)), 'rows': rows}
    write(output / 'report.json', result)


if __name__ == '__main__':
    main()
