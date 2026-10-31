"""Offline diagnostic replay of saved SQL; never a new formal model result."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT / 'packages/tableflow-bench/extraction/src')]


def main():
    from extraction.spider2_dbt.module_adapter import prepare_module_workspace, promote_source_binding
    from extraction.spider2_dbt.preflight import load_tasks
    from extraction.spider2_dbt.resources import materialize_public_workspace
    from extraction.spider2_dbt.score import score_submission_isolated
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--task', required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    output = args.output.resolve()
    if output.exists():
        raise SystemExit('Use a new diagnostic output, preserving previous evidence.')
    report = json.loads((ROOT / 'runs/spider_generalization_20261021_teacher/formal_combined_report.json').read_text(encoding='utf-8'))
    selected = [row for row in report['rows'] if row['task_id'] == args.task and row['profile'] == 'enhanced']
    if len(selected) != 1:
        raise SystemExit('Expected exactly one prior enhanced trial.')
    trial = Path(selected[0]['trial_directory'])
    root = ROOT / 'external/spider2-upstream/spider2-dbt'
    task = next(t for t in load_tasks(root / 'examples/spider2-dbt.jsonl') if t.instance_id == args.task)
    workspace = materialize_public_workspace(task, spider2_dbt_root=root, workspace=output / 'workspace')
    preparation = prepare_module_workspace(workspace)
    receipt = {'model_calls': 0, 'diagnostic_only': True, 'official_old_results_changed': False,
               'formal_accuracy_denominator_changed': False, 'task_id': args.task,
               'previous_trial': str(trial), 'replayed_files': [], 'promotions': []}
    # Replay saved non-SQL metadata edits only, never arbitrary commands or code.
    decisions = trial / 'module-artifacts/project_decisions.jsonl'
    if decisions.exists():
        for line in decisions.read_text(encoding='utf-8').splitlines():
            decision = json.loads(line)['decision']
            values = decision.get('arguments') or {}
            path = (workspace / str(values.get('path') or '')).resolve()
            if (decision.get('action') != 'write_file' or path.suffix.lower() not in {'.yml', '.yaml'}
                    or not path.is_relative_to(workspace.resolve())):
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(str(values.get('content') or ''), encoding='utf-8')
    artifacts = trial / 'module-artifacts/sql'
    for original in sorted(artifacts.rglob('*.sql')):
        path = workspace / original.relative_to(artifacts)
        if not path.resolve().is_relative_to(workspace.resolve()):
            raise ValueError('Unsafe archived artifact path')
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(original, path)
        receipt['replayed_files'].append({'path': path.relative_to(workspace).as_posix(),
                                         'sha256': hashlib.sha256(path.read_bytes()).hexdigest()})
        receipt['promotions'].extend(promote_source_binding(workspace, path, preparation))
    env = {**os.environ, 'DBT_SEND_ANONYMOUS_USAGE_STATS': 'false', 'DBT_VERSION_CHECK': 'false',
           'PYTHONUTF8': '1', 'HTTP_PROXY': 'http://127.0.0.1:9', 'HTTPS_PROXY': 'http://127.0.0.1:9'}
    with patch('requests.sessions.Session.request', side_effect=AssertionError('Offline replay forbids API calls')):
        try:
            result = subprocess.run([str(ROOT / '.venv-spider-dbt/Scripts/dbt.exe'), 'run',
                '--project-dir', str(workspace), '--profiles-dir', str(workspace), '--no-version-check'],
                cwd=workspace, env=env, capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=180)
            receipt['dbt_returncode'] = result.returncode
            (output / 'dbt.log').write_text(result.stdout + result.stderr, encoding='utf-8')
        except subprocess.TimeoutExpired:
            receipt['dbt_timeout'] = True
            result = None
        if result and result.returncode == 0:
            databases = list(workspace.glob('*.duckdb'))
            if len(databases) != 1:
                raise ValueError('Unexpected diagnostic database layout')
            submission = output / 'submission'
            destination = submission / args.task / databases[0].name
            destination.parent.mkdir(parents=True)
            shutil.copyfile(databases[0], destination)
            (submission / 'results_metadata.jsonl').write_text(json.dumps({
                'instance_id': args.task, 'answer_type': 'file', 'answer_or_path': destination.name}) + '\n', encoding='utf-8')
            receipt['diagnostic_score'] = score_submission_isolated(spider2_dbt_root=root,
                submission_dir=submission, candidate_timeout_seconds=180)
    (output / 'receipt.json').write_text(json.dumps(receipt, indent=2), encoding='utf-8')
    print(json.dumps({key: receipt.get(key) for key in ('task_id', 'model_calls', 'dbt_returncode', 'dbt_timeout', 'diagnostic_score')}))


if __name__ == '__main__':
    main()
