"""Offline native-versus-caller DBT replay; never a fresh benchmark result."""

import hashlib
import argparse
import json
import os
from pathlib import Path
import shutil
import sys
import time
from unittest.mock import patch

import duckdb

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT / 'packages/tableflow-bench/extraction/src')]
from extraction.spider2_dbt.preflight import load_tasks
from extraction.spider2_dbt.resources import materialize_public_workspace
from extraction.spider2_dbt.module_adapter import prepare_module_workspace, promote_source_binding
from extraction.spider2_dbt.runner import OurDbtGenerator, _safe_relative
from extraction.spider2_dbt.score import score_submission_isolated

HISTORY = ROOT / 'runs/spider33_20261024/model_scope_transfer_google_play_r1/trials/proposal'
OUTPUT = ROOT / 'runs/spider33_20261025/project_sql_candidates_google_play_r2'
PUBLIC = ROOT / 'external/spider2-upstream/spider2-dbt'
TASK = 'google_play001'


def read(path):
    return json.loads(path.read_text(encoding='utf-8'))


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2), encoding='utf-8')


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def quote(name):
    return '"' + name.replace('"', '""') + '"'


def same_outputs(database, original, models):
    rows = []
    with duckdb.connect(str(database), read_only=True, config={'threads': 1}) as db:
        db.execute("attach '" + str(original).replace("'", "''") + "' as original (read_only)")
        for model in models:
            target = 'main.' + quote(Path(model).stem)
            columns = [row[0] for row in db.execute('describe select * from ' + target).fetchall()]
            old_columns = [row[0] for row in db.execute('describe select * from original.' + target).fetchall()]
            if set(columns) != set(old_columns):
                rows.append({'model': model, 'equal': False, 'reason': 'Column interface differs.'})
                continue
            projection = ', '.join(quote(name) for name in columns)
            left, right = ('select ' + projection + ' from ' + prefix + target for prefix in ('', 'original.'))
            difference = db.execute('select count(*) from ((' + left + ' except all ' + right +
                                    ') union all (' + right + ' except all ' + left + ')) delta').fetchone()[0]
            rows.append({'model': model, 'equal': difference == 0, 'different_rows': difference,
                         'candidate_rows': db.execute('select count(*) from ' + target).fetchone()[0]})
    return {'verified': bool(rows) and all(row['equal'] for row in rows), 'rows': rows}


def main():
    if OUTPUT.exists():
        raise ValueError('Fresh owned replay required; no automatic retry.')
    record_file = HISTORY / 'records.jsonl'
    if record_file.exists():
        record = json.loads(record_file.read_text(encoding='utf-8').splitlines()[-1])
    else:
        record_file = HISTORY / 'summary.json'
        record = read(record_file)['record']
    config = read(HISTORY / 'trial_config.json')
    original_metadata = [json.loads(line) for line in
                         (HISTORY / 'submission/results_metadata.jsonl').read_text(encoding='utf-8').splitlines()]
    if len(original_metadata) != 1 or original_metadata[0]['instance_id'] != TASK:
        raise ValueError('Exactly one original candidate required.')
    original = _safe_relative(HISTORY / 'submission' / TASK, original_metadata[0]['answer_or_path'])
    immutable = {str(PUBLIC / 'examples' / TASK / name): value for name, value in config['public_input_hashes'].items()}
    immutable.update({str(record_file): digest(record_file), str(original): digest(original)})
    if any(digest(Path(name)) != expected for name, expected in immutable.items()):
        raise ValueError('Public inputs or historical evidence changed.')
    actions = record['metadata']['actions']
    writes = [row for row in actions if row['action'] == 'write_file' and row['response'].get('success') is True]
    models = list(dict.fromkeys(row['arguments']['path'].replace('\\', '/') for row in writes
                               if row['arguments']['path'].endswith('.sql')))
    if len(models) != 2 or any(not row['arguments'].get('content') for row in writes):
        raise ValueError('This fixed diagnostic requires exactly the two saved explicit model drafts.')
    sql_root = HISTORY / 'module-artifacts/sql'
    if {file.relative_to(sql_root).as_posix() for file in sql_root.rglob('*.sql')} != set(models):
        raise ValueError('Saved physical SQL does not cover the same two models.')
    task = next(row for row in load_tasks(PUBLIC / 'examples/spider2-dbt.jsonl') if row.instance_id == TASK)
    OUTPUT.mkdir(parents=True)
    shutil.copy2(Path(__file__), OUTPUT / 'runtime.py')
    save(OUTPUT / 'plan.json', {'kind': 'offline_saved_drafts_not_fresh_generation', 'task_id': TASK,
        'model_calls': 0, 'api_cost_usd': 0, 'candidate_choice_uses_score': False,
        'models': models, 'historical_record_sha256': digest(record_file),
        'arms': ['recorded_native', 'caller_draft_with_public_ancestors'],
        'declared_difference': 'Caller DBT drafts require their public upstream dependency closure to materialize.'})
    for arm in ('recorded_native', 'caller_draft_with_public_ancestors'):
        workspace = materialize_public_workspace(task, spider2_dbt_root=PUBLIC, workspace=OUTPUT / arm / 'project')
        preparation = prepare_module_workspace(workspace)
        for event in writes:
            path = _safe_relative(workspace, event['arguments']['path'])
            path.parent.mkdir(parents=True, exist_ok=True)
            text = event['arguments']['content']
            if path.suffix == '.sql' and arm == 'recorded_native':
                text = _safe_relative(sql_root, event['arguments']['path']).read_text(encoding='utf-8')
            path.write_text(text, encoding='utf-8')
            if path.suffix == '.sql':
                promote_source_binding(workspace, path, preparation)
        save(OUTPUT / arm / 'frozen_inputs.json', {
            path.relative_to(workspace).as_posix(): digest(path)
            for path in workspace.rglob('*') if path.is_file()})
    for name in list(os.environ):
        if any(word in name.upper() for word in ('API_KEY', 'API_TOKEN', 'AUTH_TOKEN')):
            os.environ.pop(name)
    os.environ.update(DBT_SEND_ANONYMOUS_USAGE_STATS='false', DBT_VERSION_CHECK='false', SPIDER2_DBT_SCORER_THREADS='1')
    executor = OurDbtGenerator(model='offline', api_base='http://offline.invalid/v1', api_key='unused',
        dbt_executable=str(ROOT / '.venv-spider-dbt/Scripts/dbt.exe'))
    results = []
    with patch('requests.sessions.Session.request', side_effect=AssertionError('Offline replay forbids APIs')):
        for arm in ('recorded_native', 'caller_draft_with_public_ancestors'):
            workspace = OUTPUT / arm / 'project'
            options = ['--select', *[(('+' if arm.startswith('caller') else '') + Path(model).stem) for model in models]]
            started = time.monotonic()
            result = {'arm': arm, 'model_calls': 0, 'api_cost_usd': 0}
            try:
                run = executor._run_dbt(workspace, {'command': 'run', 'options': options})
                result['build'] = run
                save(OUTPUT / arm / 'build.json', run)
                if not run['validation_success']:
                    result['status'] = 'build_failed'
                else:
                    database = _safe_relative(workspace, original.name)
                    if arm == 'recorded_native':
                        result['historical_output_equivalence'] = same_outputs(database, original, models)
                        if not result['historical_output_equivalence']['verified']:
                            result['status'] = 'baseline_reconstruction_not_equivalent'
                            results.append(result)
                            break
                    submission = OUTPUT / arm / 'submission'
                    candidate = submission / TASK / database.name
                    candidate.parent.mkdir(parents=True)
                    shutil.copy2(database, candidate)
                    (submission / 'results_metadata.jsonl').write_text(json.dumps(original_metadata[0]) + '\n', encoding='utf-8')
                    result['status'] = 'candidate_frozen'
                    result['candidate_sha256'] = digest(candidate)
            except Exception as error:
                result.update(status='unverified', error_type=type(error).__name__, error=str(error))
            result['seconds'] = time.monotonic() - started
            results.append(result)
            save(OUTPUT / 'execution.json', {'rows': results})
            print(json.dumps({'arm': arm, 'status': result['status']}), flush=True)
            if arm == 'recorded_native' and result['status'] != 'candidate_frozen':
                break
        # Neither score is read until candidate generation is finished.
        for result in results:
            if result['status'] != 'candidate_frozen':
                continue
            result['official_score'] = score_submission_isolated(spider2_dbt_root=PUBLIC,
                submission_dir=OUTPUT / result['arm'] / 'submission', candidate_timeout_seconds=360)
    unchanged = all(digest(Path(name)) == expected for name, expected in immutable.items())
    report = {'kind': 'offline_saved_draft_comparison_not_fresh_accuracy', 'rows': results,
              'model_calls': 0, 'api_cost_usd': 0, 'original_evidence_unchanged': unchanged,
              'historical_answers_merged': False, 'full_cohort_accuracy': None}
    save(OUTPUT / 'report.json', report)
    if not unchanged:
        raise ValueError('Replay changed original evidence.')
    print(json.dumps({'model_calls': 0, 'results': [{key: row.get(key) for key in
        ('arm', 'status', 'historical_output_equivalence', 'official_score')} for row in results]}), flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--fresh-validation-history', action='store_true')
    if parser.parse_args().fresh_validation_history:
        HISTORY = ROOT / 'runs/spider33_20261024/provided_validation_r2/paid_controller/google_play001__enhanced/trial'
        OUTPUT = ROOT / 'runs/spider33_20261025/project_sql_candidates_fresh_google_play_r1'
    main()
