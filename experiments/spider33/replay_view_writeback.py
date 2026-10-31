"""Zero-model repair of recorded view binding, never a fresh accuracy result."""

import hashlib
import argparse
import json
import os
from pathlib import Path
import shutil
import sys
from unittest.mock import patch

import duckdb

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT / 'packages/tableflow-bench/extraction/src')]
from extraction.spider2_dbt.module_adapter import model_contract
from extraction.spider2_dbt.writeback import protect_model_writeback
from extraction.spider2_dbt.score import score_submission_isolated

PUBLIC = ROOT / 'external/spider2-upstream/spider2-dbt'
TRIAL = ROOT / 'runs/spider33_20261024/provided_validation_r2/paid_controller/f1001__enhanced/trial'
OUTPUT = ROOT / 'runs/spider33_20261025/view_writeback_replay_r1'
TASK = 'f1001'


def read(path):
    return json.loads(path.read_text(encoding='utf-8'))


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2), encoding='utf-8')


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def quote(name):
    return '"' + name.replace('"', '""') + '"'


def main():
    if OUTPUT.exists():
        raise ValueError('Existing counterfactual artifacts must not be overwritten.')
    config = read(TRIAL / 'trial_config.json')
    initial = PUBLIC / 'examples' / TASK
    immutable = {str(initial / name): value for name, value in config['public_input_hashes'].items()}
    metadata = [json.loads(line) for line in (TRIAL / 'submission/results_metadata.jsonl').read_text(encoding='utf-8').splitlines()]
    if len(metadata) != 1 or metadata[0]['instance_id'] != TASK:
        raise ValueError('One original canonical candidate required.')
    original = (TRIAL / 'submission' / TASK / metadata[0]['answer_or_path']).resolve()
    if not original.is_relative_to((TRIAL / 'submission').resolve()):
        raise ValueError('Candidate path escapes its owner.')
    immutable[str(original)] = digest(original)
    if any(digest(Path(name)) != expected for name, expected in immutable.items()):
        raise ValueError('Original public input or candidate changed.')
    OUTPUT.mkdir(parents=True)
    source_db = initial / original.name
    plans = []
    for file in sorted((TRIAL / 'module-artifacts/sql').rglob('*.sql')):
        relative = file.relative_to(TRIAL / 'module-artifacts/sql')
        sql = file.read_text(encoding='utf-8')
        binding = protect_model_writeback(initial, initial / relative, sql, model_contract(initial, initial / relative))
        item = {'model_path': relative.as_posix(), 'saved_sql_sha256': digest(file), **binding}
        if binding['status'] == 'unsupported':
            raise ValueError('Recorded view writeback cannot be verified: ' + binding['reason'])
        if binding['status'] == 'rewritten':
            with duckdb.connect(str(source_db), read_only=True, config={'threads': 1, 'enable_external_access': False}) as db:
                left, right = '(' + sql + ')', '(' + binding['sql'] + ')'
                difference = db.execute('select count(*) from ((select * from ' + left + ' except all select * from ' +
                    right + ') union all (select * from ' + right + ' except all select * from ' + left + ')) delta').fetchone()[0]
                item['original_query_rows'] = db.execute('select count(*) from ' + left).fetchone()[0]
            if difference:
                raise ValueError('Binding rewrite changes the original query result on the actual public input.')
            item['query_rowbag_difference'] = difference
        plans.append(item)
    if not any(item['status'] == 'rewritten' for item in plans):
        raise ValueError('No actual self-referential writeback was found.')
    save(OUTPUT / 'plan.json', {'kind': 'saved_sql_binding_only_not_fresh_generation', 'model_calls': 0,
        'api_cost_usd': 0, 'uses_score_to_choose_sql': False, 'plans': plans})
    database = OUTPUT / 'submission' / TASK / original.name
    database.parent.mkdir(parents=True)
    shutil.copy2(original, database)
    with duckdb.connect(str(database), config={'threads': 1, 'enable_external_access': False}) as db:
        before = {(schema, name): sql for schema, name, sql in db.execute(
            'select schema_name,view_name,sql from duckdb_views() where not internal').fetchall()}
        changed = set()
        for item in plans:
            if item['status'] != 'rewritten':
                continue
            matches = [identity for identity in before if identity[1].casefold() == Path(item['model_path']).stem.casefold()]
            if len(matches) != 1:
                raise ValueError('No unique existing destination view; do not guess its schema.')
            schema, name = matches[0]
            db.execute('create or replace view ' + quote(schema) + '.' + quote(name) + ' as ' + item['sql'])
            item['repaired_relation_rows'] = db.execute('select count(*) from ' + quote(schema) + '.' + quote(name)).fetchone()[0]
            changed.add(matches[0])
        after = {(schema, name): sql for schema, name, sql in db.execute(
            'select schema_name,view_name,sql from duckdb_views() where not internal').fetchall()}
        if {identity for identity in before.keys() | after.keys() if before.get(identity) != after.get(identity)} != changed:
            raise ValueError('Binding repair modified other view definitions.')
    (database.parent.parent / 'results_metadata.jsonl').write_text(json.dumps(metadata[0]) + '\n', encoding='utf-8')
    save(OUTPUT / 'candidate_receipt.json', {'candidate_sha256': digest(database), 'plans': plans,
        'model_calls': 0, 'scoring_not_yet_started': True})
    os.environ['SPIDER2_DBT_SCORER_THREADS'] = '1'
    with patch('requests.sessions.Session.request', side_effect=AssertionError('Offline replay forbids APIs')):
        baseline = score_submission_isolated(spider2_dbt_root=PUBLIC, submission_dir=TRIAL / 'submission', candidate_timeout_seconds=360)
        repaired = score_submission_isolated(spider2_dbt_root=PUBLIC, submission_dir=database.parent.parent, candidate_timeout_seconds=360)
    unchanged = all(digest(Path(name)) == expected for name, expected in immutable.items())
    if not unchanged:
        raise ValueError('Offline replay modified original evidence.')
    report = {'kind': 'deterministic_saved_candidate_binding_repair_not_fresh_accuracy', 'model_calls': 0,
        'api_cost_usd': 0, 'baseline': baseline, 'repaired': repaired, 'historical_scores_merged': False,
        'original_evidence_unchanged': unchanged, 'expanded_models': [item['model_path'] for item in plans if item['status'] == 'rewritten']}
    save(OUTPUT / 'report.json', report)
    print(json.dumps(report))


def rebuild_saved_models():
    from extraction.spider2_dbt.preflight import load_tasks
    from extraction.spider2_dbt.resources import materialize_public_workspace
    from extraction.spider2_dbt.module_adapter import prepare_module_workspace, promote_source_binding
    from extraction.spider2_dbt.runner import OurDbtGenerator
    destination = OUTPUT.with_name('view_writeback_build_r1')
    if destination.exists():
        raise ValueError('Do not repeat an existing local rebuild.')
    plan = read(OUTPUT / 'plan.json')
    task = next(row for row in load_tasks(PUBLIC / 'examples/spider2-dbt.jsonl') if row.instance_id == TASK)
    config = read(TRIAL / 'trial_config.json')
    initial = PUBLIC / 'examples' / TASK
    if any(digest(initial / name) != expected for name, expected in config['public_input_hashes'].items()):
        raise ValueError('Public inputs changed.')
    destination.mkdir(parents=True)
    for arm in ('unprotected', 'protected'):
        workspace = materialize_public_workspace(task, spider2_dbt_root=PUBLIC, workspace=destination / arm / 'project')
        preparation = prepare_module_workspace(workspace)
        for item in plan['plans']:
            relative = Path(item['model_path'])
            saved = TRIAL / 'module-artifacts/sql' / relative
            if digest(saved) != item['saved_sql_sha256']:
                raise ValueError('Recorded generated SQL changed.')
            text = item['sql'] if arm == 'protected' else saved.read_text(encoding='utf-8')
            path = workspace / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding='utf-8')
            promote_source_binding(workspace, path, preparation)
        save(destination / arm / 'frozen_inputs.json', {
            file.relative_to(workspace).as_posix(): digest(file) for file in workspace.rglob('*') if file.is_file()})
    save(destination / 'plan.json', {'kind': 'paired_saved_sql_materialization_not_fresh_generation',
        'model_calls': 0, 'api_cost_usd': 0, 'arms': ['unprotected', 'protected'],
        'same_four_recorded_model_outputs': True, 'difference': 'View binding only; both build all four saved models.',
        'source_plan_sha256': digest(OUTPUT / 'plan.json')})
    for name in list(os.environ):
        if any(word in name.upper() for word in ('API_KEY', 'API_TOKEN', 'AUTH_TOKEN')):
            os.environ.pop(name)
    os.environ.update(DBT_SEND_ANONYMOUS_USAGE_STATS='false', DBT_VERSION_CHECK='false', SPIDER2_DBT_SCORER_THREADS='1')
    executor = OurDbtGenerator(model='offline', api_base='http://offline.invalid/v1', api_key='unused',
        dbt_executable=str(ROOT / '.venv-spider-dbt/Scripts/dbt.exe'))
    results = []
    with patch('requests.sessions.Session.request', side_effect=AssertionError('Offline rebuild forbids APIs')):
        for arm in ('unprotected', 'protected'):
            workspace = destination / arm / 'project'
            run = executor._run_dbt(workspace, {'command': 'run', 'options': ['--select',
                *[Path(item['model_path']).stem for item in plan['plans']]]})
            save(destination / arm / 'build.json', run)
            submission = destination / arm / 'submission'
            candidate = submission / TASK / 'f1.duckdb'
            candidate.parent.mkdir(parents=True)
            shutil.copy2(workspace / candidate.name, candidate)
            (submission / 'results_metadata.jsonl').write_text(json.dumps({
                'instance_id': TASK, 'answer_type': 'file', 'answer_or_path': candidate.name}) + '\n', encoding='utf-8')
            results.append({'arm': arm, 'build_success': run['validation_success'],
                            'candidate_sha256': digest(candidate)})
        # Both candidates are frozen before consulting either score.
        for row in results:
            row['score'] = score_submission_isolated(spider2_dbt_root=PUBLIC,
                submission_dir=destination / row['arm'] / 'submission', candidate_timeout_seconds=360)
    unchanged = all(digest(initial / name) == expected for name, expected in config['public_input_hashes'].items())
    report = {'kind': 'paired_saved_sql_materialization_not_fresh_accuracy', 'model_calls': 0,
              'api_cost_usd': 0, 'rows': results, 'public_inputs_unchanged': unchanged,
              'formal_scores_modified': False, 'historical_answers_merged': False}
    save(destination / 'report.json', report)
    print(json.dumps(report))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--rebuild-models', action='store_true')
    rebuild_saved_models() if parser.parse_args().rebuild_models else main()
