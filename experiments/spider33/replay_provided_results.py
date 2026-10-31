"""Zero-model saved-project replay of initial-table reuse, not a fresh run.

All policy decisions use public contracts and pre-action snapshots. Both arms
are frozen before official scoring. Historical labels only verify reconstruction.
"""

import argparse
import json
import os
from pathlib import Path
import shutil
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT / 'packages/tableflow-bench/extraction/src')]

from prepare_aggregate_repair_diagnostic import freeze_rebuild, verify_public, offline
from score_declared_counterfactual import read, write, digest, child, bounded_process
from extraction.spider2_dbt.module_adapter import ModuleDbtGenerator, prepare_module_workspace, model_contract, promote_source_binding
from extraction.spider2_dbt.provided_results import snapshot_provided_relations, prepare_snapshot_reuse
from extraction.spider2_dbt.preflight import load_tasks
from extraction.spider2_dbt.resources import materialize_public_workspace
from extraction.spider2_dbt.score import score_submission_isolated


def runtime_hashes():
    files = {Path(__file__), Path(__file__).with_name('prepare_aggregate_repair_diagnostic.py'),
             Path(__file__).with_name('score_declared_counterfactual.py')}
    for directory in (ROOT / 'src/tableflow', ROOT / 'packages/tableflow-bench/extraction/src/extraction/spider2_dbt'):
        files.update(directory.rglob('*.py'))
    return {str(path.relative_to(ROOT)): digest(path) for path in sorted(files)}


def verify_runtime(expected):
    if runtime_hashes() != expected:
        raise ValueError('Runtime changed during offline replay; do not publish mixed-policy results.')


def run_case(cohort, task, output):
    trial = cohort / 'cohort' / (task.instance_id + '__enhanced') / 'trial'
    config = read(trial / 'trial_config.json')
    benchmark = ROOT / 'external/spider2-upstream/spider2-dbt'
    public = benchmark / 'examples' / task.instance_id
    verify_public(public, config['public_input_hashes'])
    metadata = read(trial / 'summary.json')['record']['metadata']
    output.mkdir(parents=True)
    frozen = output / 'frozen'
    frozen.mkdir()
    # Only final writes reconstruct a final saved project. Earlier proposals
    # legitimately differ from its archived final SQL; do not treat them as it.
    actions = metadata['actions']
    last = {row['arguments']['path'].replace('\\', '/'): index for index, row in enumerate(actions)
            if row.get('action') == 'write_file' and row.get('response', {}).get('success')}
    final_metadata = {**metadata, 'actions': [row for index, row in enumerate(actions)
        if row.get('action') != 'write_file' or not row.get('response', {}).get('success')
        or last[row['arguments']['path'].replace('\\', '/')] == index]}
    recipe = freeze_rebuild(trial, final_metadata, frozen)
    routes, substitutions = {}, []
    # Materialize and freeze both routes before reading any official labels.
    for route in ('baseline', 'provided'):
        workspace = materialize_public_workspace(task, spider2_dbt_root=benchmark, workspace=output / route)
        preparation = prepare_module_workspace(workspace)
        manifest = snapshot_provided_relations(workspace) if route == 'provided' else None
        for name, expected in recipe['edits'].items():
            source = child(frozen, name)
            if digest(source) != expected:
                raise ValueError('Frozen archived edit changed.')
            target = child(workspace, name.removeprefix('final-edits/'))
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
            if target.suffix == '.sql':
                promote_source_binding(workspace, target, preparation)
        if route == 'provided':
            generator = ModuleDbtGenerator(model='offline', api_base='http://offline.invalid/v1', api_key='offline',
                dbt_executable='dbt', source_root=ROOT / 'src', profile='enhanced',
                module_provided_relation_mode='initial_snapshot', artifact_dir=output / 'reuse-artifacts')
            generator._objective = task.instruction
            generator.runtime_metadata.update(provided_relations=manifest, workspace_preparation=preparation)
            for name in recipe['edits']:
                target = child(workspace, name.removeprefix('final-edits/'))
                if target.suffix != '.sql':
                    continue
                plan = prepare_snapshot_reuse(workspace, manifest, name=target.stem,
                                              contract=model_contract(workspace, target))
                if plan['status'] != 'candidate':
                    continue
                response = generator._write_provided_relation(workspace, target,
                    {'path': target.relative_to(workspace).as_posix(), 'content': target.read_text(encoding='utf-8')})
                if not response or not response['success']:
                    raise ValueError('Prepared reuse failed real Entry execution.')
                substitutions.append({'model_path': target.relative_to(workspace).as_posix(),
                    'source': plan['snapshot'], 'sql_sha256': digest(target)})
        routes[route] = workspace
    write(output / 'frozen_policy.json', {'policy': 'Reuse matching public-contract initial materialized relation; '
        'unchanged archived final SQL elsewhere. Not a new generation or whole-cohort result.',
        'model_calls': 0, 'recipe': recipe, 'substitutions': substitutions,
        'public_input_hashes': config['public_input_hashes'], 'labels_read_for_selection': False})
    results = {}
    for route, workspace in routes.items():
        environment = {key: value for key, value in os.environ.items() if not key.startswith('DBT_')}
        environment.update(DBT_PROFILES_DIR=str(workspace), DBT_SEND_ANONYMOUS_USAGE_STATS='false',
                           DBT_VERSION_CHECK='false', PYTHONUTF8='1')
        codes = []
        for index, command in enumerate(recipe['commands']):
            process = bounded_process([str(ROOT / '.venv-spider-dbt/Scripts/dbt.exe'), *command],
                cwd=workspace, env=environment, timeout=120)
            (output / (route + '-' + str(index) + '.log')).write_text(process.stdout + process.stderr, encoding='utf-8')
            codes.append(process.returncode)
            if process.returncode:
                break
        results[route] = {'returncodes': codes}
        if any(codes):
            continue
        databases = list(workspace.glob('*.duckdb'))
        if len(databases) != 1:
            raise ValueError('Candidate database ambiguous.')
        submission = output / (route + '-submission')
        folder = submission / task.instance_id
        folder.mkdir(parents=True)
        shutil.copy2(databases[0], folder / databases[0].name)
        (submission / 'results_metadata.jsonl').write_text(json.dumps({'instance_id': task.instance_id,
            'answer_or_path': databases[0].name, 'answer_type': 'file'}) + '\n', encoding='utf-8')
        results[route]['official'] = score_submission_isolated(spider2_dbt_root=benchmark,
            submission_dir=submission, candidate_timeout_seconds=40)
    old = read(trial / 'summary.json')['score']['rows']
    new = results.get('baseline', {}).get('official', {}).get('rows', [])
    verified = bool(len(old) == len(new) == 1 and not old[0].get('error') and not new[0].get('error')
                    and old[0].get('score') == new[0].get('score'))
    verify_public(public, config['public_input_hashes'])
    return {'task_id': task.instance_id, 'model_calls': 0, 'api_cost_usd': 0,
        'baseline_reproduced': verified, 'substitutions': substitutions, 'results': results,
        'scope': 'Archived SQL + new input-reuse counterfactual, not fresh full-task policy accuracy.'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cohort', type=Path, required=True)
    parser.add_argument('--selection-manifest', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--task-ids', help='Explicit diagnostic subset of the frozen audit selection; not a cohort score.')
    args = parser.parse_args()
    output, cohort = args.output.resolve(), args.cohort.resolve()
    if output.exists() or not output.is_relative_to(ROOT / 'runs') or not cohort.is_relative_to(ROOT / 'runs'):
        raise SystemExit('Fresh owned runs output required.')
    selection = read(args.selection_manifest)
    names = [row['task_id'] for row in selection['tasks']]
    if args.task_ids:
        requested = args.task_ids.split(',')
        if len(set(requested)) != len(requested) or set(requested) - set(names):
            raise SystemExit('Diagnostic subset must come from the frozen selection.')
        names = requested
    if not names or len(names) > 9 or len(set(names)) != len(names):
        raise SystemExit('Require the frozen initial audit selection of up to nine distinct tasks.')
    benchmark = ROOT / 'external/spider2-upstream/spider2-dbt'
    tasks = {task.instance_id: task for task in load_tasks(benchmark / 'examples/spider2-dbt.jsonl')}
    output.mkdir(parents=True)
    runtime = runtime_hashes()
    write(output / 'manifest.json', {'tasks': names, 'selection_manifest_sha256': digest(args.selection_manifest),
        'model_calls': 0, 'api_cost_usd': 0,
        'runtime_hashes': runtime})
    rows = []
    with offline():
        for name in names:
            verify_runtime(runtime)
            try:
                result = run_case(cohort, tasks[name], output / name)
            except Exception as exc:
                result = {'task_id': name, 'status': 'unverified', 'error_type': type(exc).__name__,
                          'reason': str(exc)[:700], 'model_calls': 0, 'api_cost_usd': 0}
            verify_runtime(runtime)
            rows.append(result)
            write(output / (name + '.json'), result)
            print(json.dumps({'task_id': name, 'baseline_reproduced': result.get('baseline_reproduced'),
                'substitutions': len(result.get('substitutions') or []), 'results': result.get('results'),
                'error': result.get('reason')}), flush=True)
    verify_runtime(runtime)
    write(output / 'report.json', {'model_calls': 0, 'api_cost_usd': 0, 'rows': rows, 'runtime_unchanged': True,
        'fresh_cohort_accuracy_verified': False, 'formal_results_modified': False})


if __name__ == '__main__':
    main()
