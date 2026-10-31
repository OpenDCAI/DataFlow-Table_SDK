"""Offline saved-project counterfactual, NOT a fresh agent benchmark.

Only single-call, single-SQL-edit trials are supported. Freeze both candidates
before reading labels; require baseline reconstruction to reproduce its score.
No model/HTTP calls or automatic retries. Original artifacts are read-only.
"""

import argparse
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT / 'packages/tableflow-bench/extraction/src')]


def read(path):
    return json.loads(path.read_text(encoding='utf-8'))


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False), encoding='utf-8')


def child(root, relative):
    if not isinstance(relative, str) or not relative:
        raise ValueError('Missing relative artifact path.')
    target = (root / relative).resolve()
    if not target.is_relative_to(root.resolve()):
        raise ValueError('Artifact path escaped its owner.')
    return target


def bounded_process(command, *, timeout, **kwargs):
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               text=True, encoding='utf-8', errors='replace', **kwargs)
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        if os.name == 'nt':
            subprocess.run(['taskkill', '/PID', str(process.pid), '/T', '/F'],
                           capture_output=True, timeout=15, check=False)
        if process.poll() is None:
            process.kill()
        process.communicate(timeout=15)
        raise
    return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)


def prepare_pair(trial):
    """Read public packets/SQL only; no score/answer metadata enters SQL generation."""
    from extraction.spider2_dbt.module_adapter import physical_sql
    from extraction.spider2_dbt.public_inputs import build_public_input_plan, compile_public_select, _root_variable_values
    from tableflow.extraction.core.logical_inputs import inline_logical_inputs, _query
    from tableflow.extraction.core.declared_plan import prepare_declared_candidate
    import sqlglot

    # summary carries labels; load only the recorded module/action fields here.
    metadata = read(trial / 'summary.json')['record']['metadata']
    calls = metadata.get('extraction_module_calls') or []
    if len(calls) != 1 or not calls[0].get('success'):
        raise ValueError('Only one successfully saved module call is supported.')
    call = calls[0]
    if call.get('input_scope', {}).get('effective_mode') != 'logical':
        raise ValueError('Only an explicitly prepared logical scope is supported.')
    capture = call['module_request']
    packet_file = child(trial / 'module-artifacts', capture['snapshot_path'])
    if digest(packet_file) != capture['sha256']:
        raise ValueError('Captured module request hash changed.')
    packet = read(packet_file)
    docs = json.loads(packet['semantic_context'])
    bindings = {}
    readers = {'.csv': 'read_csv_auto', '.parquet': 'read_parquet', '.json': 'read_json_auto'}
    for row in call['source_bridge']:
        if 'public_file' in row:
            name = row['public_file']
            if Path(name).is_absolute() or '..' in Path(name).parts:
                raise ValueError('Unsafe public source file.')
            bindings[row['alias']] = ('file:' + readers[Path(name).suffix.lower()], name)
        else:
            bindings[row['alias']] = (row['schema'], row['table'])
    dependencies = docs.get('public_logical_model_context') or {}
    proposal = docs['untrusted_sql_proposal']
    plan = build_public_input_plan(proposal, bindings, dependencies)
    if plan['status'] != 'ready' or plan['requested_inputs'] != call['input_scope'].get('requested_inputs'):
        raise ValueError('Primary-only caller scope cannot be reconstructed exactly.')
    _, used = _query(call['last_sql'])
    if set(used) - {name.casefold() for name in plan['requested_inputs']}:
        raise ValueError('Saved native SQL uses an optional input whose exact definition is unavailable.')
    candidate = compile_public_select(proposal, bindings, dependencies.get('public_sources') or [],
                                     relation_variables=_root_variable_values(dependencies))
    prepared = prepare_declared_candidate(candidate, available_inputs=packet['input_aliases'],
                                         required_columns=packet['required_columns'] or [])
    if prepared['status'] != 'candidate':
        raise ValueError('Caller plan does not satisfy its explicit preparation contract.')
    candidate_sql = physical_sql(inline_logical_inputs(prepared['sql'], plan['definitions']), bindings)
    native_sql = physical_sql(inline_logical_inputs(call['last_sql'], plan['definitions']), bindings)
    artifact_root = trial / 'module-artifacts/sql'
    artifacts = list(artifact_root.rglob('*'))
    files = [file for file in artifacts if file.is_file()]
    model_path = packet['model_path'].replace('\\', '/')
    if len(files) != 1 or files[0].relative_to(artifact_root).as_posix() != model_path:
        raise ValueError('Only one exact final SQL artifact is supported.')
    saved_sql = files[0].read_text(encoding='utf-8')
    normalize = lambda sql: sqlglot.parse_one(sql, read='duckdb').sql(dialect='duckdb')
    if normalize(native_sql) != normalize(saved_sql):
        raise ValueError('Saved final SQL is not the captured module output.')
    actions = metadata.get('actions') or []
    for action in actions:
        if action.get('action') == 'write_file':
            break
        if action.get('action') == 'run_dbt':
            raise ValueError('Pre-module DBT execution prevents exact starting-state reconstruction.')
    if any(row.get('action') == 'write_file' and (row.get('arguments') or {}).get('path', '').replace('\\', '/') != model_path
           for row in actions):
        raise ValueError('Additional unarchived edits cannot be reconstructed.')
    runs = [row['arguments'] for row in actions if row.get('action') == 'run_dbt'
            and row.get('response', {}).get('success') and row['arguments'].get('command') in {'run', 'build'}]
    if not runs:
        raise ValueError('No successful saved DBT build command.')
    command = runs[-1]
    options = command.get('options') or []
    if not isinstance(options, list) or not all(isinstance(option, str) for option in options):
        raise ValueError('Unsafe DBT options.')
    if any(option.startswith(('--vars', '--project-dir', '--profiles-dir', '--target-path', '--log-path'))
           or Path(option).is_absolute() for option in options):
        raise ValueError('Unsupported DBT path/variable override.')
    return {'model_path': model_path, 'packet_sha256': capture['sha256'], 'required_columns': packet['required_columns'] or [],
            'baseline_sql': saved_sql, 'declared_sql': candidate_sql, 'command': command,
            'captured_source_bridge': call['source_bridge']}


def run_case(cohort, task_id, owned, result_dir):
    from extraction.spider2_dbt.module_adapter import prepare_module_workspace, export_sources
    from extraction.spider2_dbt.preflight import load_tasks
    from extraction.spider2_dbt.resources import materialize_public_workspace
    from extraction.spider2_dbt.score import score_submission_isolated
    import duckdb

    trial = cohort / 'cohort' / (task_id + '__enhanced') / 'trial'
    pair = prepare_pair(trial)
    benchmark = ROOT / 'external/spider2-upstream/spider2-dbt'
    config = read(trial / 'trial_config.json')
    public = benchmark / 'examples' / task_id
    for name, expected in config['public_input_hashes'].items():
        if digest(child(public, name)) != expected:
            raise ValueError('Public input changed since the recorded trial.')
    # Record choices and hashes before any scoring/old-label comparison.
    write(result_dir / (task_id + '.frozen_pair.json'), {
        key: value for key, value in pair.items() if key != 'captured_source_bridge'})
    task = next(row for row in load_tasks(benchmark / 'examples/spider2-dbt.jsonl') if row.instance_id == task_id)
    results = {}
    for route in ('baseline', 'declared'):
        workspace = materialize_public_workspace(task, spider2_dbt_root=benchmark, workspace=owned / route)
        prep = prepare_module_workspace(workspace)
        private = {row['relation_alias'] for row in prep.get('raw_source_bindings', [])
                   if row.get('policy') == 'existing_raw_relation_introspectable_view'}
        _, _, bridge = export_sources(workspace, owned / (route + '-export'), owned_relation_aliases=private)
        if bridge != pair['captured_source_bridge']:
            raise ValueError('Starting physical source bridge differs from the captured call.')
        target = child(workspace, pair['model_path'])
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(pair[route + '_sql'], encoding='utf-8')
        environment = {**os.environ, 'DBT_SEND_ANONYMOUS_USAGE_STATS': 'false', 'DBT_VERSION_CHECK': 'false',
                       'PYTHONUTF8': '1'}
        process = bounded_process([str(ROOT / '.venv-spider-dbt/Scripts/dbt.exe'), pair['command']['command'],
            *pair['command'].get('options', []), '--project-dir', str(workspace), '--profiles-dir', str(workspace)],
            cwd=workspace, env=environment, timeout=120)
        results[route] = {'returncode': process.returncode, 'log_tail': (process.stdout + process.stderr)[-2500:]}
        if process.returncode:
            continue
        manifest = read(workspace / 'target/manifest.json')
        nodes = [row for row in manifest['nodes'].values() if row.get('resource_type') == 'model'
                 and row.get('original_file_path', '').replace('\\', '/') == pair['model_path']]
        if len(nodes) != 1:
            raise ValueError('Ambiguous executed model identity.')
        databases = list(workspace.glob('*.duckdb'))
        if len(databases) != 1:
            raise ValueError('Ambiguous candidate database.')
        node = nodes[0]
        with duckdb.connect(str(databases[0]), read_only=True) as db:
            columns = db.execute('SELECT column_name FROM information_schema.columns WHERE table_schema=? '
                                 'AND table_name=? ORDER BY ordinal_position', [node['schema'], node['alias']]).fetchall()
        missing = sorted({name.casefold() for name in pair['required_columns']}
                         - {row[0].casefold() for row in columns})
        results[route]['missing_explicit_outputs'] = missing
        if missing:
            continue
        submission = owned / (route + '-submission')
        folder = submission / task_id
        folder.mkdir(parents=True)
        shutil.copy2(databases[0], folder / databases[0].name)
        (submission / 'results_metadata.jsonl').write_text(json.dumps({'instance_id': task_id,
            'answer_or_path': databases[0].name, 'answer_type': 'file'}) + '\n', encoding='utf-8')
        results[route]['official'] = score_submission_isolated(spider2_dbt_root=benchmark,
            submission_dir=submission, candidate_timeout_seconds=30)
    previous_rows = read(trial / 'summary.json')['score']['rows']
    if len(previous_rows) != 1 or previous_rows[0].get('error'):
        raise ValueError('Historical score is not a valid singleton official result.')
    previous = previous_rows[0]['score']
    baseline = results.get('baseline', {}).get('official', {})
    verified = bool(baseline.get('rows') and baseline['rows'][0].get('error') is None
                    and baseline['rows'][0]['score'] == previous)
    return {'task_id': task_id, 'status': 'baseline_score_reproduced' if verified else 'baseline_not_reproduced',
            'historical_score': previous, 'model_calls': 0, 'api_cost_usd': 0, 'results': results,
            'scope': 'Fixed saved-project SQL substitution, not a fresh policy rollout or formal cohort score.'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cohort', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--task-ids', required=True)
    parser.add_argument('--worker-task')
    parser.add_argument('--owned', type=Path)
    args = parser.parse_args()
    output, cohort = args.output.resolve(), args.cohort.resolve()
    if not output.is_relative_to(ROOT / 'runs') or not cohort.is_relative_to(ROOT / 'runs'):
        raise SystemExit('Only owned run paths are supported.')
    tasks = args.task_ids.split(',')
    if (not 1 <= len(tasks) <= 6 or len(set(tasks)) != len(tasks)
            or any(not re.fullmatch(r'[a-zA-Z0-9_]+', name) for name in tasks)):
        raise SystemExit('Declare one to six distinct task IDs.')
    if args.worker_task:
        owned = args.owned.resolve()
        if args.worker_task not in tasks or not owned.is_relative_to(output) or not owned.name.startswith('owned-counterfactual-'):
            raise SystemExit('Invalid worker ownership.')
        with patch('requests.sessions.Session.request', side_effect=AssertionError('Offline counterfactual forbids HTTP')):
            try:
                row = run_case(cohort, args.worker_task, owned, output)
            except Exception as exc:
                row = {'task_id': args.worker_task, 'status': 'refused', 'reason': str(exc)[:700]}
        write(output / (args.worker_task + '.json'), row)
        return
    if output.exists():
        raise SystemExit('Use fresh output. No retries.')
    output.mkdir(parents=True)
    write(output / 'manifest.json', {'task_ids': tasks, 'selection': 'Single-call captured trials, no correctness-label selection',
        'model_calls': 0, 'api_cost_usd': 0, 'timeout_per_task_seconds': 360,
        'script_sha256': digest(Path(__file__)), 'formal_scores_modified': False})
    rows = []
    for task in tasks:
        with tempfile.TemporaryDirectory(prefix='owned-counterfactual-', dir=output) as directory:
            owned = Path(directory).resolve()
            if not owned.is_relative_to(output):
                raise ValueError('Scratch path escaped owner before recursive cleanup.')
            try:
                process = bounded_process([sys.executable, str(Path(__file__).resolve()), '--cohort', str(cohort),
                    '--output', str(output), '--task-ids', args.task_ids, '--worker-task', task, '--owned', str(owned)],
                    timeout=360)
                file = output / (task + '.json')
                row = read(file) if file.exists() else {'task_id': task, 'status': 'worker_failed', 'error': process.stderr[-600:]}
            except subprocess.TimeoutExpired:
                row = {'task_id': task, 'status': 'local_watchdog'}
        rows.append(row)
        print(json.dumps(row), flush=True)
    write(output / 'report.json', {'model_calls': 0, 'api_cost_usd': 0, 'formal_scores_modified': False,
        'fresh_agent_accuracy_verified': False, 'statuses': dict(Counter(row['status'] for row in rows)), 'rows': rows})


if __name__ == '__main__':
    main()
