"""Zero-model saved-SQL replay; metadata-only repair is not fresh accuracy."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT / 'packages/tableflow-bench/extraction/src')]
from extraction.spider2_dbt.preflight import load_tasks
from extraction.spider2_dbt.resources import materialize_public_workspace
from extraction.spider2_dbt.module_adapter import prepare_module_workspace, promote_source_binding
from extraction.spider2_dbt.runner import OurDbtGenerator, _safe_relative
from extraction.spider2_dbt.score import score_submission_isolated
from consolidate_public_metadata import plan, apply


def read(path):
    return json.loads(path.read_text(encoding='utf-8'))


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2), encoding='utf-8')


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def submission_metadata(task_id, filename):
    return {'instance_id': task_id, 'answer_or_path': filename, 'answer_type': 'file'}


def main(trial, output):
    if output.exists():
        raise ValueError('Fresh diagnostic output required')
    summary, config = read(trial / 'summary.json'), read(trial / 'trial_config.json')
    record = summary['record']
    task_id = record['task_id']
    public = ROOT / 'external/spider2-upstream/spider2-dbt'
    source = public / 'examples' / task_id
    immutable = {str(_safe_relative(source, name)): value for name, value in config['public_input_hashes'].items()}
    immutable[str(trial / 'summary.json')] = digest(trial / 'summary.json')
    immutable[str(trial / 'trial_config.json')] = digest(trial / 'trial_config.json')
    if any(digest(Path(name)) != expected for name, expected in immutable.items()):
        raise ValueError('Historical inputs or trial evidence changed')
    actions = record['metadata']['last_actions']
    writes = {}
    for action in actions:
        if action['action'] != 'write_file' or not action['response'].get('success'):
            continue
        name = action['arguments']['path'].replace('\\', '/')
        text = action['response'].get('written_sql') if name.endswith('.sql') else action['arguments'].get('content')
        if not isinstance(text, str) or not text.strip():
            raise ValueError('Historical successful write lacks exact content')
        writes[name] = text
    for name, text in writes.items():
        if name.endswith('.sql'):
            saved = _safe_relative(trial / 'module-artifacts/sql', name)
            if saved.read_text(encoding='utf-8') != text:
                raise ValueError('Saved SQL differs from recorded actual write')
            immutable[str(saved)] = digest(saved)
    output.mkdir(parents=True)
    task = next(row for row in load_tasks(public / 'examples/spider2-dbt.jsonl') if row.instance_id == task_id)
    workspace = materialize_public_workspace(task, spider2_dbt_root=public, workspace=output / 'project')
    preparation = prepare_module_workspace(workspace)
    for name, text in writes.items():
        path = _safe_relative(workspace, name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding='utf-8')
        if path.suffix == '.sql': promote_source_binding(workspace, path, preparation)
    sql_hashes = {path.relative_to(workspace).as_posix(): digest(path) for path in workspace.rglob('*.sql')}
    save(output / 'plan.json', {'task_id': task_id, 'scope': 'Posthoc saved-SQL execution diagnostic only',
        'trial': str(trial), 'model_calls': 0, 'api_cost_usd': 0, 'original_evidence': immutable,
        'writes': {name: hashlib.sha256(text.encode()).hexdigest() for name, text in writes.items()},
        'scorer_used_to_choose_edits': False, 'historical_score_changed': False})
    for name in list(os.environ):
        if any(word in name.upper() for word in ('API_KEY', 'API_TOKEN', 'AUTH_TOKEN')):
            os.environ.pop(name)
    os.environ.update(DBT_SEND_ANONYMOUS_USAGE_STATS='false', DBT_VERSION_CHECK='false', SPIDER2_DBT_SCORER_THREADS='1')
    executor = OurDbtGenerator(model='offline', api_base='http://offline.invalid/v1', api_key='unused',
                              dbt_executable=str(ROOT / '.venv-spider-dbt/Scripts/dbt.exe'))
    report = {'task_id': task_id, 'kind': 'posthoc_metadata_only_saved_sql_replay', 'model_calls': 0,
              'api_cost_usd': 0, 'fresh_accuracy': None, 'historical_scores_changed': False}
    with patch('requests.sessions.Session.request', side_effect=AssertionError('Offline replay forbids HTTP')):
        before = executor._run_dbt(workspace, {'command': 'parse', 'options': ['--no-partial-parse']})
        report['before_parse'] = before
        save(output / 'before_parse.json', before)
        if before['success'] or 'two schema.yml entries' not in before['output']:
            raise ValueError('The targeted duplicate-patch failure did not reproduce')
        started = time.monotonic()
        prepared = plan(workspace)
        report['normalization'] = apply(workspace, prepared, output / 'normalization_audit')
        report['normalization_seconds'] = time.monotonic() - started
        unchanged_sql = sql_hashes == {path.relative_to(workspace).as_posix(): digest(path) for path in workspace.rglob('*.sql')}
        if not unchanged_sql:
            raise ValueError('Metadata repair changed SQL')
        report['sql_byte_identical'] = True
        after = executor._run_dbt(workspace, {'command': 'parse', 'options': ['--no-partial-parse']})
        report['after_parse'] = after
        save(output / 'after_parse.json', after)
        if after['success']:
            build = executor._run_dbt(workspace, {'command': 'run', 'options': ['--threads', '1']})
            report['build'] = build
            save(output / 'build.json', build)
            if build['validation_success']:
                databases = list(workspace.glob('*.duckdb'))
                if len(databases) != 1:
                    raise ValueError('One local candidate database required')
                submission = output / 'submission'
                candidate = submission / task_id / databases[0].name
                candidate.parent.mkdir(parents=True)
                shutil.copy2(databases[0], candidate)
                row = submission_metadata(task_id, candidate.name)
                (submission / 'results_metadata.jsonl').write_text(json.dumps(row) + '\n', encoding='utf-8')
                report['candidate_sha256'] = digest(candidate)
                report['score'] = score_submission_isolated(spider2_dbt_root=public, submission_dir=submission,
                                                            candidate_timeout_seconds=90)
    report['original_evidence_unchanged'] = all(digest(Path(name)) == value for name, value in immutable.items())
    if not report['original_evidence_unchanged']:
        raise ValueError('Original evidence changed during replay')
    save(output / 'report.json', report)
    print(json.dumps({key: report.get(key) for key in ['task_id', 'sql_byte_identical', 'normalization_seconds',
                                                     'score', 'original_evidence_unchanged']}), flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--trial', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    main(args.trial.resolve(), args.output.resolve())
