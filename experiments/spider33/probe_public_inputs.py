"""Zero-model probe of declared upstream inputs, not a new scored attempt."""

import argparse
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import time

import duckdb


ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT / 'packages/tableflow-bench/extraction/src')]


def probe(workspace, proposal, cache, *, cli_vars):
    from extraction.spider2_dbt.module_adapter import export_sources
    from extraction.spider2_dbt.module_context import logical_dependency_context
    from extraction.spider2_dbt.public_inputs import build_public_input_plan
    from tableflow.extraction.core.logical_inputs import prepare_logical_inputs, inline_logical_inputs
    from tableflow.extraction.core.native_engine import execute_native_sql
    specs, bindings, bridge = export_sources(workspace, cache / 'physical_inputs')
    context = logical_dependency_context(workspace, proposal, bindings, cli_vars=cli_vars)
    plan = build_public_input_plan(proposal, bindings, context)
    result = {'plan': plan, 'source_bridge': bridge, 'checks': []}
    if plan['status'] == 'ready':
        prepared = prepare_logical_inputs(specs, plan['definitions'], plan['requested_inputs'],
                                          cache_directory=cache / 'logical_inputs', timeout_seconds=60)
        result['preparation'] = {key: value for key, value in prepared.items()
                                 if key not in {'preferred_datasources', 'original_datasources'}}
        if prepared['status'] == 'prepared':
            definitions = prepared.get('prepared_definitions') or []
            for name in plan['requested_inputs']:
                query = 'SELECT * FROM "' + name.replace('"', '""') + '"'
                selected = execute_native_sql(prepared['preferred_datasources'], query)
                compiled = execute_native_sql(specs, inline_logical_inputs(query, definitions))
                with duckdb.connect(config={'threads': '1'}) as db:
                    db.register('prepared', selected)
                    db.register('expanded', compiled)
                    differences = db.execute('SELECT count(*) FROM ((SELECT * FROM prepared EXCEPT ALL '
                        'SELECT * FROM expanded) UNION ALL (SELECT * FROM expanded EXCEPT ALL '
                        'SELECT * FROM prepared)) mismatches').fetchone()[0]
                result['checks'].append({'input': name, 'prepared_rows': len(selected),
                    'expanded_rows': len(compiled), 'bag_mismatches': differences})
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--task-id', required=True)
    parser.add_argument('--trial-directory', type=Path, required=True)
    parser.add_argument('--model-path', required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--confirm-no-cli-vars', action='store_true',
                        help='Resolve root variables only after checking the saved history has no overrides/config edits.')
    args = parser.parse_args()
    output = args.output.resolve()
    if not output.is_relative_to(ROOT) or output.exists():
        raise SystemExit('Use a fresh probe directory inside the project.')
    benchmark = ROOT / 'external/spider2-upstream/spider2-dbt'
    tasks = {row['instance_id'] for row in map(json.loads,
        (benchmark / 'examples/spider2-dbt.jsonl').read_text(encoding='utf-8').splitlines())}
    if args.task_id not in tasks:
        raise SystemExit('Unknown public task.')
    summary = json.loads((args.trial_directory / 'summary.json').read_text(encoding='utf-8'))
    if summary['task_id'] != args.task_id:
        raise SystemExit('Saved task/plan mismatch.')
    decisions = [json.loads(line)['decision'] for line in
        (args.trial_directory / 'module-artifacts/project_decisions.jsonl').read_text(encoding='utf-8').splitlines()]
    proposals = [row['arguments']['content'] for row in decisions if row['action'] == 'write_file'
        and row['arguments'].get('path', '').replace('\\', '/') == args.model_path.replace('\\', '/')]
    if not proposals:
        raise SystemExit('No cached caller input plan for this model.')
    if args.confirm_no_cli_vars:
        for row in decisions:
            arguments = row.get('arguments') or {}
            if row['action'] == 'write_file' and arguments.get('path', '').replace('\\', '/') == args.model_path.replace('\\', '/'):
                break
            if ((row['action'] == 'write_file' and arguments.get('path', '').endswith('dbt_project.yml'))
                    or (row['action'] == 'run_dbt' and any(isinstance(value, str) and (
                        value == '--vars' or value.startswith('--vars=')) for value in arguments.get('options') or []))):
                raise SystemExit('Saved history changed variable context; no-override confirmation is invalid.')
    output.mkdir(parents=True)
    started = time.monotonic()
    workspace = benchmark / 'examples' / args.task_id
    result = {'task_id': args.task_id, 'model_path': args.model_path, 'model_calls': 0,
        'gold_or_scoring_metadata_read': False, 'new_official_success': False,
        'scope': 'Cached caller input selection only; no proposed downstream SQL is executed.',
        'cached_proposal_sha256': hashlib.sha256(proposals[0].encode()).hexdigest(),
        'confirmed_no_prior_cli_vars': args.confirm_no_cli_vars, 'transient_inputs_retained': False}
    with tempfile.TemporaryDirectory(prefix='owned-input-probe-', dir=output) as directory:
        result.update(probe(workspace, proposals[0], Path(directory), cli_vars={} if args.confirm_no_cli_vars else None))
    result['elapsed_seconds'] = time.monotonic() - started
    result['verified'] = bool(result['checks']) and all(row['bag_mismatches'] == 0 for row in result['checks'])
    (output / 'report.json').write_text(json.dumps(result, indent=2), encoding='utf-8')
    print(json.dumps({key: result[key] for key in ('model_calls', 'new_official_success', 'verified',
                                                'elapsed_seconds', 'checks')}))


if __name__ == '__main__':
    main()
