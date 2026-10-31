"""Uniform offline replay of the five observed late-write cases; never generate SQL."""

from collections import Counter
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'packages/tableflow-bench/extraction/src'), str(Path(__file__).parent)]
from audit_materialization_revisions import events_from_messages
from extraction.spider2_dbt.models import Spider2DbtTask
from extraction.spider2_dbt.module_adapter import prepare_module_workspace, promote_source_binding, reconcile_preparation_revision
from extraction.spider2_dbt.resources import materialize_public_workspace
from extraction.spider2_dbt.runner import _safe_relative, _snapshot, _materialization_revision, _harness_finalize_candidate
from extraction.spider2_dbt.score import score_submission_isolated

PREPARED = ROOT / 'runs/spider33_20261024/provided_validation_r2'
PUBLIC = ROOT / 'external/spider2-upstream/spider2-dbt'
OUTPUT = ROOT / 'runs/spider33_20261024/materialization_replay_r1'


def read(path):
    return json.loads(path.read_text(encoding='utf-8'))


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def owned(path, root):
    path, root = path.resolve(), root.resolve()
    if not path.is_relative_to(root):
        raise ValueError('Replay path escapes its declared owner.')
    return path


def save(path, value):
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(value, indent=2) + '\n', encoding='utf-8')
    temporary.replace(path)


def captured_events(trial):
    unique = {}
    for file in sorted((trial / 'request-snapshots').glob('*.json')):
        for event in events_from_messages(read(file).get('messages') or []):
            key = (event['step'], event['action'])
            if key in unique and unique[key] != event:
                raise ValueError('Conflicting captured outcomes cannot reconstruct a workspace.')
            unique[key] = event
    return [unique[key] for key in sorted(unique)]


def apply_successful_write(workspace, preparation, event, initial_inputs=None):
    response, args = event.get('response') or {}, event.get('arguments') or {}
    if event['action'] != 'write_file' or response.get('success') is not True:
        return
    text = response.get('written_sql', args.get('content'))
    if not isinstance(text, str):
        raise ValueError('Successful captured write has no actual content.')
    target = _safe_relative(workspace, args['path'])
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding='utf-8')
    if target.suffix.lower() == '.sql':
        promotions = promote_source_binding(workspace, target, preparation)
        if initial_inputs is not None:
            reconcile_preparation_revision(initial_inputs, promotions)


def replay(task_id, audit_row, executable):
    trial = owned(PREPARED / 'paid_controller' / (task_id + '__enhanced') / 'trial', PREPARED)
    summary = read(trial / 'summary.json')
    proof = read(trial.parent / 'preflight/preflight.json')
    source = owned(PUBLIC / 'examples' / task_id, PUBLIC / 'examples')
    immutable = {str(owned(source / name, source)): expected for name, expected in proof['public_input_hashes'].items()}
    if any(digest(Path(name)) != expected for name, expected in immutable.items()):
        raise ValueError('Official public input changed since the paid run.')
    original_metadata = [json.loads(line) for line in
        (trial / 'submission/results_metadata.jsonl').read_text(encoding='utf-8').splitlines() if line.strip()]
    if len(original_metadata) != 1 or original_metadata[0]['instance_id'] != task_id:
        raise ValueError('Exactly one original candidate required.')
    original = owned(trial / 'submission' / task_id / original_metadata[0]['answer_or_path'], trial / 'submission')
    immutable[str(original)] = digest(original)
    immutable[str(trial / 'summary.json')] = digest(trial / 'summary.json')
    sql_root = trial / 'module-artifacts/sql'
    sql_files = sorted(sql_root.rglob('*.sql'))
    for file in sql_files:
        owned(file, sql_root)
        immutable[str(file)] = digest(file)
    events = captured_events(trial)
    last_build = audit_row['last_successful_build_step']
    if not last_build or not sql_files:
        raise ValueError('Captured materialization and saved final SQL are both required.')
    attempts = [event for event in events if event['action'] == 'run_dbt'
                and (event.get('arguments') or {}).get('command') in {'run', 'build'}]
    successful = [event for event in attempts if event['step'] == last_build
                  and (event.get('response') or {}).get('validation_success') is True]
    if len(successful) != 1:
        raise ValueError('Audit last-build evidence does not agree with captured outcomes.')
    task = Spider2DbtTask.from_mapping(next(json.loads(line) for line in
        (PUBLIC / 'examples/spider2-dbt.jsonl').read_text(encoding='utf-8').splitlines()
        if line.strip() and json.loads(line)['instance_id'] == task_id))
    job = owned(OUTPUT / task_id, OUTPUT)
    job.mkdir()
    started = time.monotonic()
    result = {'task_id': task_id, 'old_correct': summary['score']['correct'], 'score': None,
              'kind': 'reconstructed_source_and_saved_database_replay_not_fresh_generation',
              'model_calls': 0, 'api_cost_usd': 0}
    with tempfile.TemporaryDirectory(prefix='workspace-', dir=job) as directory:
        owned(Path(directory), job)
        workspace = Path(directory) / 'project'
        materialize_public_workspace(task, spider2_dbt_root=PUBLIC, workspace=workspace)
        before = _snapshot(workspace)
        preparation = prepare_module_workspace(workspace)
        initial_inputs = _materialization_revision(_snapshot(workspace, include_databases=False))['inputs']
        for event in events:
            if event['step'] <= last_build:
                apply_successful_write(workspace, preparation, event, initial_inputs)
        local_db = _safe_relative(workspace, original.name)
        shutil.copy2(original, local_db)
        invocation = {key: successful[0]['arguments'].get(key) or ([] if key == 'options' else 'run')
                      for key in ('command', 'options')}
        checkpoint = {**_materialization_revision(_snapshot(workspace)),
                      'coverage': 'full_project' if not invocation['options'] else 'unverified_options',
                      'dbt_options': invocation['options'], 'invocation': invocation}
        for event in events:
            if event['step'] > last_build:
                apply_successful_write(workspace, preparation, event, initial_inputs)
        # Saved physical SQL also covers a successful last write missing from
        # the next HTTP capture. Never substitute the outer agent's proposal.
        for file in sql_files:
            target = _safe_relative(workspace, file.relative_to(sql_root).as_posix())
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(file, target)
            reconcile_preparation_revision(initial_inputs, promote_source_binding(workspace, target, preparation))
        last_attempt = {key: attempts[-1]['arguments'].get(key) or ([] if key == 'options' else 'run')
                        for key in ('command', 'options')}
        _, finalization = _harness_finalize_candidate(workspace, before=before,
            dbt_executable=str(executable), materialization_checkpoint=checkpoint,
            materialization_attempt=last_attempt, initial_inputs=initial_inputs)
        result['finalization'] = finalization
        if not finalization.get('success'):
            result['state'] = 'reconstruction_build_failed_unscored'
        else:
            submission = job / 'submission'
            target = submission / task_id / local_db.name
            target.parent.mkdir(parents=True)
            shutil.copy2(local_db, target)
            metadata = {'instance_id': task_id, 'answer_or_path': local_db.name, 'answer_type': 'file'}
            (submission / 'results_metadata.jsonl').write_text(json.dumps(metadata) + '\n', encoding='utf-8')
            scoring = score_submission_isolated(spider2_dbt_root=PUBLIC, submission_dir=submission,
                                               candidate_timeout_seconds=360)
            result['official_score'] = scoring
            error = next((row.get('error') for row in scoring['rows'] if row.get('error')), None)
            result.update(state='matcher_unknown' if error else 'scored',
                          score=None if error else scoring['correct'], candidate_sha256=digest(target))
        result['elapsed_seconds'] = time.monotonic() - started
    changed = [name for name, expected in immutable.items() if digest(Path(name)) != expected]
    if changed:
        raise ValueError('Replay modified original evidence: ' + ', '.join(changed))
    result['original_evidence_unchanged'] = True
    result['immutable_sha256'] = immutable
    save(job / 'result.json', result)
    return result


def main():
    global OUTPUT
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=OUTPUT)
    OUTPUT = parser.parse_args().output.resolve()
    if OUTPUT.exists():
        raise ValueError('Fresh output required; no automatic replay retries.')
    owned(OUTPUT, ROOT / 'runs')
    OUTPUT.mkdir()
    paths = [Path(__file__), Path(__file__).with_name('audit_materialization_revisions.py'),
             ROOT / 'packages/tableflow-bench/extraction/src/extraction/spider2_dbt/runner.py',
             ROOT / 'packages/tableflow-bench/extraction/src/extraction/spider2_dbt/module_adapter.py',
             ROOT / 'packages/tableflow-bench/extraction/src/extraction/spider2_dbt/score.py']
    frozen = OUTPUT / 'runtime_snapshot'
    frozen.mkdir()
    hashes = {}
    for source in paths:
        target = frozen / source.relative_to(ROOT)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
        hashes[source.relative_to(ROOT).as_posix()] = digest(source)
    save(OUTPUT / 'runtime_sha256.json', hashes)
    for key in list(os.environ):
        if any(word in key.upper() for word in ('API_KEY', 'API_TOKEN', 'AUTH_TOKEN')):
            os.environ.pop(key)
    os.environ.update(DBT_SEND_ANONYMOUS_USAGE_STATS='false', DBT_VERSION_CHECK='false',
                      SPIDER2_DBT_SCORER_THREADS='1')
    audit = read(ROOT / 'runs/spider33_20261024/materialization_outcome_audit_r1.json')
    selected = audit['unresolved_observed_late_write_tasks']
    if len(selected) != 5 or len(set(selected)) != 5:
        raise ValueError('Exactly the complete pre-existing five-case rule is required.')
    rows_by_id = {row['task_id']: row for row in audit['rows']}
    results = []
    executable = ROOT / '.venv-spider-dbt/Scripts/dbt.exe'
    with patch('requests.sessions.Session.request', side_effect=AssertionError('Offline replay forbids model APIs')):
        for identity in selected:
            print(json.dumps({'starting': identity, 'model_calls': 0}), flush=True)
            try:
                result = replay(identity, rows_by_id[identity], executable)
            except Exception as error:
                result = {'task_id': identity, 'state': 'reconstruction_unknown', 'score': None,
                          'error_type': type(error).__name__, 'error': str(error)}
            results.append(result)
            report = {'kind': 'five_case_uniform_posthoc_replay_not_a_fresh62_score', 'model_calls': 0,
                      'api_cost_usd': 0, 'selected_cases': selected, 'completed': len(results),
                      'runtime_sha256': hashes,
                      'states': dict(Counter(row['state'] for row in results)), 'rows': results,
                      'warning': 'Reconstructed workspaces, not exact retained full historical environments. '
                                 'No new score may be substituted into the original formal run.'}
            save(OUTPUT / 'report.json', report)
            print(json.dumps({key: value for key, value in result.items()
                              if key in {'task_id', 'state', 'score', 'old_correct', 'elapsed_seconds', 'error'}}), flush=True)


if __name__ == '__main__':
    main()
