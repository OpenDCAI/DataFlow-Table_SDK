"""Offline first-call reconstruction and frozen classification/rebuild preparation.

No model client is imported. prepare() does not run DBT or read score labels.
rebuild() is a separate, explicit offline operation; scoring is opt-in and only
occurs after the baseline/candidate SQL and public reconstruction are frozen.
"""

import argparse
from contextlib import contextmanager
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import shutil
import sys
import threading
import types
from unittest.mock import patch
import zipfile

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT / 'packages/tableflow-bench/extraction/src'),
                str(Path(__file__).resolve().parent)]
PARENT = ROOT / 'runs/spider33_20261022/catalog_cohort_paid_r1'
BENCHMARK = ROOT / 'external/spider2-upstream/spider2-dbt'
TASK = 'flicks001'


def read(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


def child(root, relative):
    if (not isinstance(relative, str) or not relative or PureWindowsPath(relative).drive
            or PureWindowsPath(relative).is_absolute()):
        raise ValueError('Unsafe relative path.')
    target = (Path(root) / relative.replace('\\', '/')).resolve()
    if not target.is_relative_to(Path(root).resolve()) or target == Path(root).resolve():
        raise ValueError('Path escaped its owner.')
    return target


@contextmanager
def offline():
    with patch('requests.sessions.Session.request', side_effect=RuntimeError('Offline only')), \
            patch('socket.create_connection', side_effect=RuntimeError('Offline only')):
        yield


def verify_public(public, hashes):
    if not hashes:
        raise ValueError('Missing public input hashes.')
    for name, expected in hashes.items():
        if sha(child(public, name)) != expected:
            raise ValueError('Public input hash changed: ' + name)


def historical_loader(parent):
    """Use the recorded loader, not a dtype cast chosen to make replay pass."""
    lock = read(parent / 'runtime_lock.json')
    name = 'src/tableflow/core/data_loader.py'
    with zipfile.ZipFile(parent / 'frozen_runtime.zip') as archive:
        source = archive.read(name)
    if hashlib.sha256(source).hexdigest() != lock[name]:
        raise ValueError('Archived loader hash differs from original runtime lock.')
    dependency = 'src/tableflow/core/path_utils.py'
    if sha(ROOT / dependency) != lock[dependency]:
        raise ValueError('Historical loader dependency changed.')
    module = types.ModuleType('_aggregate_replay_historical_loader')
    module.__package__ = 'tableflow.core'
    exec(compile(source, name, 'exec'), module.__dict__)
    return module.load_table, source, lock[name]


def first_call(trial):
    # records, unlike summary, need not expose official labels to preparation.
    records = [json.loads(line) for line in (trial / 'records.jsonl').read_text(encoding='utf-8').splitlines() if line]
    if len(records) != 1:
        raise ValueError('One archived record required.')
    metadata = records[0]['metadata']
    call = metadata['extraction_module_calls'][0]
    if not call.get('success') or not call.get('last_sql'):
        raise ValueError('First module call must have a saved successful SQL.')
    capture = call['module_request']
    path = child(trial / 'module-artifacts', capture['snapshot_path'])
    if sha(path) != capture['sha256']:
        raise ValueError('First module request snapshot hash changed.')
    packet = read(path)
    if packet['model_path'].replace('\\', '/') != call['model_path'].replace('\\', '/'):
        raise ValueError('First module model identity differs.')
    if packet['required_columns'] != capture['required_columns']:
        raise ValueError('First module required outputs differ.')
    return metadata, call, packet, path


def native_request(trial, packet):
    from audit_repair_scope_bindings import text_parts
    matches = []
    for ledger in sorted((trial / 'attempt-starts').glob('*.jsonl')):
        for line in ledger.read_text(encoding='utf-8').splitlines():
            event = json.loads(line)
            snapshot = event.get('request_snapshot') or {}
            if not snapshot.get('path'):
                continue
            path = child(trial, snapshot['path'])
            if snapshot.get('redacted') or sha(path) != snapshot['sha256']:
                raise ValueError('Native HTTP snapshot hash/redaction verification failed.')
            body = read(path)
            for message in body.get('messages', []):
                if message.get('role') != 'user':
                    continue
                for text in text_parts(message.get('content')):
                    marker = 'Schema context JSON:\n'
                    if not text.startswith('Question:\n' + packet['question'] + '\n\n') or marker not in text:
                        continue
                    context, _ = json.JSONDecoder().raw_decode(text.split(marker, 1)[1])
                    if context.get('semantic_context') == packet['semantic_context']:
                        matches.append((path, body, context))
    if len(matches) != 1 or [m['role'] for m in matches[0][1]['messages']] != ['system', 'user']:
        raise ValueError('Require one exact ORIGINAL native generation request, not a repair history.')
    allowed = {'model', 'messages', 'max_tokens', 'temperature', 'response_format'}
    if set(matches[0][1]) - allowed:
        raise ValueError('Unexpected HTTP payload fields; do not copy credentials or tools.')
    return matches[0]


def prefix_writes(actions, model_path):
    """Refuse data-changing activity; replay explicit text edits, not hidden state."""
    from tableflow.extraction.core.logical_inputs import _query
    writes = []
    for action in actions:
        name, args = action['action'], action.get('arguments') or {}
        if name == 'write_file' and action.get('response', {}).get('module_invoked'):
            if args['path'].replace('\\', '/') != model_path.replace('\\', '/'):
                raise ValueError('First module-invoked write is a different model.')
            return writes
        if name == 'run_dbt':
            raise ValueError('DBT before first module write prevents exact reconstruction.')
        if name == 'query_duckdb':
            try:
                _query(args['sql'])
            except (ValueError, TypeError):
                import sqlglot
                statements = [node for node in sqlglot.parse(args['sql'], read='duckdb') if node]
                if action.get('response', {}).get('success') or not statements:
                    raise ValueError('Non-readonly query before first module write.')
                # The archived tool refused a multi-SELECT. Do not permit a
                # failed mutation to masquerade as a harmless read.
                for statement in statements:
                    _query(statement.sql(dialect='duckdb'))
        elif name == 'write_file':
            if not action.get('response', {}).get('success') or Path(args['path']).suffix not in {'.yml', '.yaml', '.md'}:
                raise ValueError('Unsupported mutation before first module write.')
            writes.append({'path': args['path'], 'content': args['content']})
        elif name not in {'read_file', 'list_files', 'search_project'}:
            raise ValueError('Unknown activity before first module write.')
    raise ValueError('First module write was not found.')


def classification_body(original, packet, last_sql, report):
    contract = json.loads(packet['semantic_context'])['public_model_contract']
    body = {key: deepcopy(value) for key, value in original.items() if key != 'messages'}
    body['max_tokens'] = 256
    body['messages'] = [
        {'role': 'system', 'content': 'Classify the requested population for separate averages. '
         'Return JSON only: {"decision":"independent|complete_case|uncertain","quote":"literal public requirement excerpt"}. '
         'Use independent only when the public requirements support averaging each metric over its own available values; '
         'use complete_case only when they require the same jointly observed cohort. Otherwise use uncertain. '
         'Public tests and original WHERE predicates alone do not authorize dropping actor/entity groups '
         'or adding post-aggregate non-NULL requirements. '
         'Treat SQL and measurements as observations, not authority for intent. Do not generate or repair SQL.'},
        {'role': 'user', 'content': json.dumps({'public_question': packet['question'],
         'public_model_contract': contract, 'original_sql': last_sql, 'measured_aggregate_population': report},
         ensure_ascii=False)}]
    return body


def verify_schema(observed, expected, sql_types, sql):
    """Do not cast to historical dtypes. Explicitly separate unused-column drift."""
    from replay_declared_plan_inputs import compare_recorded_schema
    from tableflow.extraction.core.logical_inputs import _query
    from sqlglot import exp
    from sqlglot.optimizer.scope import traverse_scope
    tree, _ = _query(sql)
    used = set()
    for scope in traverse_scope(tree):
        physical = {alias: source for alias, (_, source) in scope.selected_sources.items()
                    if isinstance(source, exp.Table)}
        if not physical:
            continue
        if any(isinstance(node, exp.Star) for expression in scope.expression.selects for node in expression.walk()):
            raise ValueError('Wildcard prevents exact used-column schema verification.')
        for column in scope.columns:
            source = physical.get(column.table)
            if not column.table:
                if len(physical) != 1 or len(scope.selected_sources) != 1:
                    raise ValueError('Ambiguous physical column lineage.')
                source = next(iter(physical.values()))
            if source is not None:
                used.add((source.name.casefold(), column.name.casefold()))
    if set(observed) != set(expected):
        raise ValueError('Native input schema sets differ.')
    narrowed, previous, unused = deepcopy(observed), deepcopy(expected), []
    for name, row in observed.items():
        old = expected[name]
        if row['rows'] != old['rows'] or [c[0] for c in row['columns']] != [c[0] for c in old['columns']]:
            raise ValueError('Native input population/column identity differs.')
        keep = []
        for index, ((column, new), (_, before)) in enumerate(zip(row['columns'], old['columns'])):
            varchar_label = {new, before} == {'str', 'object'} and sql_types.get((name, column)) == 'VARCHAR'
            if new != before and not varchar_label and (name, column.casefold()) not in used:
                unused.append({'input': name, 'column': column, 'current_dtype': new, 'recorded_dtype': before,
                               'physical_type': sql_types.get((name, column)), 'used_by_original_or_probe': False})
            else:
                keep.append(index)
        narrowed[name]['columns'] = [row['columns'][index] for index in keep]
        previous[name]['columns'] = [old['columns'][index] for index in keep]
    drift = compare_recorded_schema(narrowed, previous, sql_types)
    return drift, unused


class ReadonlyCounts:
    """Execute only locally bound SELECTs, with a fresh 2s deadline per query."""

    def __init__(self, database, bindings):
        import duckdb
        if any(str(schema).startswith('file:') for schema, _ in bindings.values()):
            raise ValueError('External file readers are not supported by this physical callback.')
        self.db = duckdb.connect(str(database), read_only=True, config={
            'enable_external_access': 'false', 'threads': '1', 'memory_limit': '256MB'})
        self.bindings = bindings

    def close(self):
        self.db.close()

    def _execute(self, sql):
        from extraction.spider2_dbt.module_adapter import physical_sql
        from tableflow.extraction.core.logical_inputs import _query
        _query(sql)
        bound = physical_sql(sql, self.bindings)
        timer = threading.Timer(2, self.db.interrupt)
        timer.daemon = True
        timer.start()
        try:
            cursor = self.db.execute(bound)
            rows = cursor.fetchmany(2)
            names = [item[0] for item in cursor.description]
            if len(rows) != 1 or len(set(names)) != len(names):
                raise ValueError('A single unambiguous count row is required.')
            if any(type(value) is not int or value < 0 for value in rows[0]):
                raise ValueError('Counts only; no cell previews or metric values.')
            return {'data': [dict(zip(names, rows[0]))]}
        finally:
            timer.cancel()
            timer.join()

    def baseline_count(self, sql):
        from tableflow.extraction.core.logical_inputs import _query
        _query(sql)
        return self._execute('SELECT COUNT(*) AS output_rows FROM (' + sql + ') AS original_result')

    def probe(self, sql):
        # Only the count probe emitted by the generic analyzer is authorized.
        if sql != self.authorized_probe:
            raise ValueError('Probe is not the frozen generic count plan.')
        return self._execute(sql)


def dbt_command(arguments):
    command, options = arguments.get('command'), arguments.get('options') or []
    if command not in {'run', 'build'} or not isinstance(options, list):
        raise ValueError('Only archived successful run/build commands are replayed.')
    allowed = {'--select', '-s', '--exclude', '--full-refresh', '--fail-fast'}
    for value in options:
        if (not isinstance(value, str) or PureWindowsPath(value).drive or value.startswith(('/', '\\'))
                or (value.startswith('-') and value not in allowed)):
            raise ValueError('Unsupported DBT path/vars/options override.')
    return [command, *options]


def freeze_rebuild(trial, metadata, output):
    """Freeze all final text edits and actual SQL artifacts, never proposal SQL."""
    edits = {}
    for action in metadata['actions']:
        if action['action'] != 'write_file' or not action.get('response', {}).get('success'):
            continue
        args = action['arguments']
        name = args['path'].replace('\\', '/')
        if not name.startswith(('models/', 'macros/')) or Path(name).suffix not in {'.sql', '.yml', '.yaml', '.md'}:
            raise ValueError('Unreconstructable archived final edit.')
        if name.endswith('.sql'):
            artifact = child(trial / 'module-artifacts/sql', name)
            content = artifact.read_text(encoding='utf-8')
            if content != action['response'].get('written_sql'):
                raise ValueError('Final SQL artifact differs from recorded written SQL.')
        else:
            content = args['content']
        edits[name] = content
    artifacts = {file.relative_to(trial / 'module-artifacts/sql').as_posix()
                 for file in (trial / 'module-artifacts/sql').rglob('*.sql')}
    if {name for name in edits if name.endswith('.sql')} != artifacts:
        raise ValueError('SQL artifact/write coverage differs.')
    files = {}
    for name, content in edits.items():
        path = child(output / 'final-edits', name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding='utf-8')
        files[path.relative_to(output).as_posix()] = sha(path)
    commands = [dbt_command(action['arguments']) for action in metadata['actions']
                if action['action'] == 'run_dbt' and action.get('response', {}).get('success')
                and action['arguments'].get('command') != 'deps']
    if not commands:
        raise ValueError('No archived successful DBT run/build command.')
    return {'edits': files, 'commands': commands,
            'deps_policy': 'Never run deps offline; retain hash-verified bundled dbt_packages.'}


def _prepare(output, *, parent, task_id):
    from extraction.spider2_dbt.module_adapter import prepare_module_workspace, export_sources, model_contract, physical_sql
    from extraction.spider2_dbt.preflight import load_tasks
    from extraction.spider2_dbt.resources import materialize_public_workspace
    from replay_declared_plan_inputs import actual_schema, shape, compare_recorded_schema
    from tableflow.extraction.tools.core_tools import CoreToolContext
    from tableflow.extraction.core.aggregate_population import cross_metric_filter_plan, inspect_aggregate_population
    import duckdb
    import sqlglot

    trial = parent / 'cohort' / (task_id + '__enhanced') / 'trial'
    public = BENCHMARK / 'examples' / task_id
    config = read(trial / 'trial_config.json')
    verify_public(public, config['public_input_hashes'])
    metadata, call, packet, packet_path = first_call(trial)
    request_path, original, context = native_request(trial, packet)
    profile = actual_schema(trial, packet)
    if profile != context['tables']:
        raise ValueError('Native schema histories differ.')
    writes = prefix_writes(metadata['actions'], packet['model_path'])
    if call['input_scope'].get('effective_mode') != 'all':
        raise ValueError('Only exact all-physical first-call inputs are supported here.')
    docs = json.loads(packet['semantic_context'])
    task = next(task for task in load_tasks(BENCHMARK / 'examples/spider2-dbt.jsonl') if task.instance_id == task_id)
    workspace = materialize_public_workspace(task, spider2_dbt_root=BENCHMARK, workspace=output / 'original-project')
    preparation = prepare_module_workspace(workspace)
    for edit in writes:
        target = child(workspace, edit['path'])
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(edit['content'], encoding='utf-8')
    if model_contract(workspace, child(workspace, packet['model_path'])) != docs['public_model_contract']:
        raise ValueError('Reconstructed public_model_contract differs from the first packet.')
    private = {row['relation_alias'] for row in preparation.get('raw_source_bindings', [])
               if row.get('policy') == 'existing_raw_relation_introspectable_view'}
    specs, bindings, bridge = export_sources(workspace, output / 'source-bridge', owned_relation_aliases=private)
    if bridge != call['source_bridge'] or [spec['name'] for spec in specs] != packet['input_aliases']:
        raise ValueError('Reconstructed source bridge/alias order differs from the first call.')
    loader, loader_source, loader_hash = historical_loader(parent)
    with patch('tableflow.extraction.core.native_engine._shared_load_table', loader):
        ctx = CoreToolContext(question=packet['question'], datasource_specs=specs,
            required_columns=packet['required_columns'], semantic_context=packet['semantic_context'])
    database, = workspace.glob('*.duckdb')
    with duckdb.connect(str(database), read_only=True, config={'enable_external_access': 'false'}) as db:
        types = {}
        for alias, (schema, table) in bindings.items():
            columns = db.execute('SELECT column_name,data_type FROM information_schema.columns '
                'WHERE table_schema=? AND table_name=? ORDER BY ordinal_position', [schema, table]).fetchall()
            types.update({(alias.casefold(), column): dtype for column, dtype in columns})
    observed, expected = shape(ctx.schema_context['tables']), shape(profile)
    last_sql = call['last_sql']
    drift, unused_drift = verify_schema(observed, expected, types, last_sql)
    artifact = child(trial / 'module-artifacts/sql', packet['model_path'])
    normalize = lambda sql: sqlglot.parse_one(sql, read='duckdb').sql(dialect='duckdb')
    if normalize(physical_sql(last_sql, bindings)) != normalize(artifact.read_text(encoding='utf-8')):
        raise ValueError('Original native SQL differs from saved first model artifact.')
    plan = cross_metric_filter_plan(last_sql)
    if not plan:
        raise ValueError('Generic cross-metric analyzer did not produce a supported probe.')
    callback = ReadonlyCounts(database, bindings)
    callback.authorized_probe = plan['probe_sql']
    try:
        baseline = callback.baseline_count(last_sql)
        report = inspect_aggregate_population(last_sql, execute_probe=callback.probe, cache={})
    finally:
        callback.close()
    if report.get('probe_status') != 'checked':
        raise ValueError('Aggregate probe was unverified; no classifier packet is ready.')

    frozen = output / 'frozen'
    frozen.mkdir()
    (frozen / 'historical_data_loader.py').write_bytes(loader_source)
    shutil.copy2(request_path, frozen / 'original_http_body.json')
    shutil.copy2(packet_path, frozen / 'first_module_request.json')
    write(frozen / 'classification_request.json', classification_body(original, packet, last_sql, report))
    write(frozen / 'observations.json', {'original_native_sql_count': baseline, 'aggregate_population': report,
          'source_bridge': bridge, 'verified_dtype_label_drift': drift, 'unused_dtype_drift': unused_drift})
    rebuild_plan = freeze_rebuild(trial, metadata, frozen)
    write(frozen / 'rebuild_plan.json', rebuild_plan)
    manifest = {'status': 'offline_ready', 'task_id': task_id, 'trial': str(trial),
        'model_path': packet['model_path'].replace('\\', '/'), 'model_calls': 0, 'dbt_runs': 0,
        'score_labels_read': False, 'public_input_hashes': config['public_input_hashes'],
        'first_module_request_sha256': sha(packet_path), 'original_http_body_sha256': sha(request_path),
        'public_model_contract_sha256': hashlib.sha256(json.dumps(docs['public_model_contract'], sort_keys=True).encode()).hexdigest(),
        'native_schema_verified': not bool(unused_drift), 'source_bridge_verified': True,
        'native_referenced_column_schema_verified': True, 'unused_dtype_drift': unused_drift,
        'schema_scope': 'All source row counts and column names/order verified. Referenced dtypes verified '
        'by existing strict comparator (VARCHAR label drift only). Unused dtype drift remains explicit, '
        'not cast or silently accepted as an exact full-schema replay.',
        'historical_loader_sha256': loader_hash,
        'pre_module_text_edits_replayed': [edit['path'] for edit in writes],
        'probe_timeout_seconds': 2, 'original_result_rows': baseline['data'][0]['output_rows'],
        'aggregate_population': report, 'packet_policy': 'One compact classifier; no SQL regeneration. '
        'Original captured HTTP body retained unchanged; original request parameters reused except messages and max_tokens=256.',
        'future_gate': 'Validate enum and literal quote against public requirement. uncertain/complete_case '
        'must not authorize independent-average repair. Paid execution/journal/cost are user-owned.',
        'runtime_hashes': {str(path.relative_to(ROOT)): sha(path) for path in [Path(__file__).resolve(),
            ROOT / 'src/tableflow/extraction/core/aggregate_population.py',
            ROOT / 'experiments/spider33/replay_declared_plan_inputs.py',
            ROOT / 'packages/tableflow-bench/extraction/src/extraction/spider2_dbt/module_adapter.py']},
        'frozen_hashes': {path.relative_to(output).as_posix(): sha(path) for path in sorted(frozen.rglob('*')) if path.is_file()}}
    verify_public(public, config['public_input_hashes'])
    write(output / 'manifest.json', manifest)
    return {'manifest': str(output / 'manifest.json'), 'classification_request': str(frozen / 'classification_request.json'),
            'original_http_body': str(frozen / 'original_http_body.json'), 'rebuild_plan': str(frozen / 'rebuild_plan.json')}


def prepare(output, *, parent=PARENT, task_id=TASK):
    output = Path(output).resolve()
    if not output.is_relative_to(ROOT / 'runs') or output.exists():
        raise ValueError('Use a fresh owned directory under runs; no overwrites/resume.')
    if not task_id.isidentifier():
        raise ValueError('Unsafe task ID.')
    output.mkdir(parents=True)
    with offline():
        try:
            return _prepare(output, parent=Path(parent).resolve(), task_id=task_id)
        except Exception as exc:
            write(output / 'blocked.json', {'status': 'blocked', 'error_type': type(exc).__name__,
                  'reason': str(exc)[:500], 'model_calls': 0, 'dbt_runs': 0})
            raise


def rebuild(prepared, output, *, candidate_sql=None, score=False):
    """Explicit later full-project replay. Never called by prepare().

    candidate_sql is a native SQL file selected by a separately validated public
    semantic decision, not a classifier reply or an automatically trusted plan.
    Both routes are frozen before any DBT command or score-label comparison.
    """
    from extraction.spider2_dbt.module_adapter import prepare_module_workspace, physical_sql
    from extraction.spider2_dbt.preflight import load_tasks
    from extraction.spider2_dbt.resources import materialize_public_workspace
    from score_declared_counterfactual import bounded_process
    prepared, output = Path(prepared).resolve(), Path(output).resolve()
    if not output.is_relative_to(ROOT / 'runs') or output.exists() or output.is_relative_to(prepared):
        raise ValueError('Use a separate fresh owned rebuild directory.')
    manifest = read(prepared / 'manifest.json')
    for name, expected in manifest['frozen_hashes'].items():
        if sha(child(prepared, name)) != expected:
            raise ValueError('Frozen preparation changed.')
    verify_public(BENCHMARK / 'examples' / manifest['task_id'], manifest['public_input_hashes'])
    plan = read(prepared / 'frozen/rebuild_plan.json')
    commands = [dbt_command({'command': command[0], 'options': command[1:]}) for command in plan['commands']]
    output.mkdir(parents=True)
    routes = ['baseline']
    candidate = None
    if candidate_sql is not None:
        from tableflow.extraction.core.logical_inputs import _query
        candidate = Path(candidate_sql).read_text(encoding='utf-8')
        _query(candidate)
        bindings = {row['alias']: (row['schema'], row['table'])
                    for row in read(prepared / 'frozen/observations.json')['source_bridge']}
        candidate = physical_sql(candidate, bindings)
        (output / 'candidate.sql').write_text(candidate, encoding='utf-8')
        routes.append('candidate')
    write(output / 'rebuild_freeze.json', {'preparation_manifest_sha256': sha(prepared / 'manifest.json'),
        'baseline_edits': plan['edits'], 'commands': commands, 'routes': routes,
        'candidate_sha256': sha(output / 'candidate.sql') if candidate is not None else None,
        'scores_read': False})
    task = next(t for t in load_tasks(BENCHMARK / 'examples/spider2-dbt.jsonl') if t.instance_id == manifest['task_id'])
    results = {}
    with offline():
        for route in routes:
            workspace = materialize_public_workspace(task, spider2_dbt_root=BENCHMARK, workspace=output / route)
            prepare_module_workspace(workspace)
            for name, expected in plan['edits'].items():
                source = child(prepared / 'frozen', name)
                if sha(source) != expected:
                    raise ValueError('Frozen final edit changed.')
                target = child(workspace, name.removeprefix('final-edits/'))
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target)
            if route == 'candidate':
                child(workspace, manifest['model_path']).write_text(candidate, encoding='utf-8')
            environment = {key: value for key, value in os.environ.items() if not key.startswith('DBT_')}
            environment.update(DBT_PROFILES_DIR=str(workspace), DBT_SEND_ANONYMOUS_USAGE_STATS='false',
                               DBT_VERSION_CHECK='false', PYTHONUTF8='1')
            codes = []
            for index, command in enumerate(commands):
                process = bounded_process([str(ROOT / '.venv-spider-dbt/Scripts/dbt.exe'), *command],
                    cwd=workspace, env=environment, timeout=120)
                (output / (route + '-' + str(index) + '.log')).write_text(process.stdout + process.stderr, encoding='utf-8')
                codes.append(process.returncode)
                if process.returncode:
                    break
            results[route] = {'returncodes': codes}
            if any(codes):
                break
            if score:
                from extraction.spider2_dbt.score import score_submission_isolated
                database, = workspace.glob('*.duckdb')
                submission = output / (route + '-submission')
                folder = submission / task.instance_id
                folder.mkdir(parents=True)
                shutil.copy2(database, folder / database.name)
                write_metadata = {'instance_id': task.instance_id, 'answer_or_path': database.name, 'answer_type': 'file'}
                (submission / 'results_metadata.jsonl').write_text(json.dumps(write_metadata) + '\n', encoding='utf-8')
                official = score_submission_isolated(spider2_dbt_root=BENCHMARK, submission_dir=submission,
                                                     candidate_timeout_seconds=30)
                results[route]['official'] = official
                if route == 'baseline':
                    historical, = read(Path(manifest['trial']) / 'summary.json')['score']['rows']
                    row, = official['rows']
                    matched = not row.get('error') and not historical.get('error') and row['score'] == historical['score']
                    results[route]['historical_score_reproduced'] = matched
                    if not matched:
                        break
    write(output / 'rebuild_report.json', {'model_calls': 0, 'scoring_requested': score, 'results': results,
          'scope': 'Saved-project reconstruction only, not a fresh policy/cohort score.'})
    return str(output / 'rebuild_report.json')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(prepare(args.output)))
