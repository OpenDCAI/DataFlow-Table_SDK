"""One archived-module relationship diagnostic, not a fresh cohort trial."""

import argparse
import json
from pathlib import Path
import sys
import threading

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT / 'packages/tableflow-bench/extraction/src')]
import duckdb
import sqlglot
from tableflow.extraction.core.context_retrieval import rank_relationship_definitions
from tableflow.extraction.core.join_fanout import inspect_join_fanout
from extraction.spider2_dbt.module_adapter import physical_sql
from extraction.spider2_dbt.module_context import logical_dependency_context
from extraction.spider2_dbt.public_inputs import compile_public_select, _root_variable_values
from prepare_aggregate_repair_diagnostic import native_request, freeze_rebuild, verify_public, child, offline
from run_portfolio_selection import read, write, digest


def prepare(trial, model_path, output):
    trial, output = trial.resolve(), output.resolve()
    if output.exists() or not output.is_relative_to(ROOT / 'runs') or not trial.is_relative_to(ROOT / 'runs'):
        raise ValueError('Owned saved trial and fresh preparation required.')
    config = read(trial / 'trial_config.json')
    records = [json.loads(line) for line in (trial / 'records.jsonl').read_text().splitlines() if line.strip()]
    if len(records) != 1:
        raise ValueError('One saved task record required.')
    metadata = records[0]['metadata']
    calls = metadata['extraction_module_calls']
    matches = [call for call in calls if call['model_path'].replace('\\', '/') == model_path]
    if len(matches) != 1 or not matches[0].get('success'):
        raise ValueError('One successful captured module identity required.')
    call = matches[0]
    capture = call['module_request']
    packet_path = child(trial / 'module-artifacts', capture['snapshot_path'])
    if digest(packet_path) != capture['sha256']:
        raise ValueError('Captured module request changed.')
    packet = read(packet_path)
    request_path, original, _ = native_request(trial, packet)
    task_id = config['task_id']
    public = ROOT / 'external/spider2-upstream/spider2-dbt/examples' / task_id
    verify_public(public, config['public_input_hashes'])
    if any('schema' not in row for row in call['source_bridge']):
        raise ValueError('Only named local physical tables are supported in this diagnostic.')
    bindings = {row['alias']: (row['schema'], row['table']) for row in call['source_bridge']}
    submission = [json.loads(line) for line in (trial / 'submission/results_metadata.jsonl').read_text().splitlines() if line.strip()]
    if len(submission) != 1:
        raise ValueError('One saved candidate database required.')
    database = child(trial / 'submission' / task_id, submission[0]['answer_or_path'])
    source_hash = digest(database)
    with duckdb.connect(str(database), read_only=True,
            config={'threads': '1', 'enable_external_access': 'false', 'memory_limit': '256MB'}) as db:
        def execute(query):
            timer = threading.Timer(2, db.interrupt)
            timer.start()
            try:
                cursor = db.execute(physical_sql(query, bindings))
                return {'data': [dict(zip([col[0] for col in cursor.description], row)) for row in cursor.fetchall()]}
            finally:
                timer.cancel()
                timer.join()
        observed = inspect_join_fanout(call['last_sql'], execute_probe=execute, cache={})
    if observed['status'] != 'observed' or not observed['warnings']:
        raise ValueError('A verified multiplying edge is required before this small diagnostic.')
    definitions, skipped = [], []
    for file in sorted((public / 'models').rglob('*.sql')):
        if (file.stat().st_size > 100_000 or not file.resolve().is_relative_to(public.resolve())
                or 'dbt_packages' in file.parts):
            continue
        text = file.read_text(encoding='utf-8')
        try:
            context = logical_dependency_context(public, text, bindings, cli_vars={})
            compiled = compile_public_select(text, bindings, context.get('public_sources') or [],
                relation_variables=_root_variable_values(context))
            tree = sqlglot.parse_one(compiled, read='duckdb')
            columns = list(tree.named_selects)
            definitions.append({'name': file.stem, 'path': file.relative_to(public).as_posix(),
                'source_sha256': digest(file), 'sql': text, 'output_columns': columns})
        except (ValueError, TypeError, SyntaxError, sqlglot.errors.SqlglotError) as exc:
            skipped.append({'path': file.relative_to(public).as_posix(), 'reason': type(exc).__name__})
    context = rank_relationship_definitions(packet['required_columns'], definitions,
        excluded_names=[Path(row['model_path'].replace('\\', '/')).stem for row in calls])
    if not context['documents']:
        raise ValueError('No supported public relationship definition; do not pay for an empty-context probe.')
    output.mkdir(parents=True)
    frozen = output / 'frozen'
    frozen.mkdir()
    write(frozen / 'original_http_body.json', original)
    write(frozen / 'module_request.json', packet)
    feedback = {'prior_generated_sql': call['last_sql'], 'join_prefix_observation': observed,
        'related_public_definitions': context,
        'instructions': 'Reconsider this module using the original complete question and contract above. '
            'A shared employee is not necessarily a transaction association. Verify role, grain and coverage. '
            'The counts are observations, not expected output sizes. A more specific bridge can be sparse; '
            'do not fabricate missing customers, impose non-null filters, choose arbitrary MIN/MAX, '
            'or add DISTINCT just to suppress multiplicity. Return the same JSON SQL response format.'}
    if len(json.dumps(feedback, ensure_ascii=False)) > 7500:
        raise ValueError('Feedback exceeds the small diagnostic budget.')
    payload = {**original, 'messages': [*original['messages'],
        {'role': 'user', 'content': json.dumps(feedback, ensure_ascii=False)}]}
    write(frozen / 'repair_request.json', payload)
    write(frozen / 'observations.json', {'source_bridge': call['source_bridge'],
        'join_observation': observed, 'definition_context': context, 'skipped_definitions': skipped,
        'source_scope': 'Final saved database; not certified invocation-time input. No fresh-agent accuracy claim.'})
    recipe = freeze_rebuild(trial, metadata, frozen)
    write(frozen / 'rebuild_plan.json', recipe)
    if digest(database) != source_hash:
        raise ValueError('Saved source changed during readonly diagnostic.')
    verify_public(public, config['public_input_hashes'])
    runtime = [Path(__file__), ROOT / 'src/tableflow/extraction/core/join_fanout.py',
        ROOT / 'src/tableflow/extraction/core/context_retrieval.py',
        ROOT / 'packages/tableflow-bench/extraction/src/extraction/spider2_dbt/public_inputs.py',
        ROOT / 'packages/tableflow-bench/extraction/src/extraction/spider2_dbt/module_adapter.py',
        ROOT / 'experiments/spider33/prepare_aggregate_repair_diagnostic.py']
    manifest = {'status': 'offline_ready', 'task_id': task_id, 'model_path': model_path,
        'trial': str(trial), 'model_calls': 0, 'public_input_hashes': config['public_input_hashes'],
        'saved_database_sha256': source_hash, 'original_request_sha256': digest(request_path),
        'module_packet_sha256': digest(packet_path), 'maximum_model_calls': 1, 'automatic_retries': False,
        'scope': 'Post-hoc one-module repair diagnostic with complete original HTTP context. '
            'Counts come from saved final inputs, not a fresh or exact invocation replay. '
            'No model correctness or whole-task improvement established by preparation.',
        'runtime_hashes': {str(file.relative_to(ROOT)): digest(file) for file in runtime},
        'frozen_hashes': {file.relative_to(output).as_posix(): digest(file) for file in frozen.rglob('*') if file.is_file()}}
    write(output / 'manifest.json', manifest)
    return {'task_id': task_id, 'related_definitions': [row['name'] for row in context['documents']],
        'observed_edges': observed['edges'], 'model_calls': 0}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--trial', type=Path, required=True)
    parser.add_argument('--model-path', required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    with offline():
        print(json.dumps(prepare(args.trial, args.model_path, args.output)))
