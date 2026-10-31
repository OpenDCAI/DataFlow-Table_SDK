"""Offline-only preparation of a same-policy, old/new observation comparison."""

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import zipfile


ROOT = Path(__file__).resolve().parents[2]
PARENT = ROOT / 'runs/spider33_20261022/catalog_replay_paid_r1'
SCRIPTS = ROOT / 'packages/tableflow-bench/extraction/scripts'
EXPECTED_CHANGE = {'tableflow/extraction/core/result_checks.py'}


def comparison_config(kind):
    if kind == 'partial_feedback':
        return {'parent': PARENT, 'task_id': 'tickit002',
            'arms': ['without_partial_feedback', 'with_partial_feedback'],
            'changed': EXPECTED_CHANGE, 'added': set(),
            'description': 'Only product result_checks differs; no source-choice or prompt-policy ablation.'}
    if kind == 'scope_binding':
        return {'parent': ROOT / 'runs/spider33_20261022/catalog_cohort_paid_r1',
            'task_id': 'greenhouse001', 'arms': ['without_scope_fix', 'with_scope_fix'],
            'changed': {'tableflow/extraction/tools/repair_tools.py'},
            'added': {'tableflow/extraction/core/sql_binding.py'},
            'description': 'Only repair binding analysis differs; original SQL, data and generation policy unchanged.'}
    raise ValueError('Unknown comparison kind.')


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2), encoding='utf-8')


def source_hashes(source):
    return {path.relative_to(source).as_posix(): sha(path)
            for path in sorted((source / 'tableflow/extraction').rglob('*.py'))}


def source_delta(control, candidate, comparison='partial_feedback'):
    configuration = comparison_config(comparison)
    if set(control) - set(candidate) or set(candidate) - set(control) != configuration['added']:
        raise ValueError('Product file inventory differs; not an isolated observation comparison.')
    changed = {name for name in control if control[name] != candidate[name]}
    if changed != configuration['changed']:
        raise ValueError('Unexpected product changes: ' + repr(sorted(changed)))
    return sorted(changed | configuration['added'])


def compare_preflight(control, candidate):
    for arm in (control, candidate):
        if not arm.get('ready_for_model') or arm.get('model_calls') != 0:
            raise ValueError('Both offline gates must pass with zero model calls.')
    keys = ('profile', 'task_id', 'module_generation_policy', 'scorer_policy',
            'scorer_timeout_seconds', 'project_request_timeout_seconds', 'public_input_hashes',
            'harness_sources', 'public_context_probe', 'project_state')
    for key in keys:
        if control.get(key) != candidate.get(key):
            raise ValueError('Paired gate differs beyond the declared product change: ' + key)
    return list(keys)


def command(output, arm, task_id='tickit002'):
    return [sys.executable, str(SCRIPTS / 'run_spider2_module_trial.py'),
        '--root', str(ROOT / 'external/spider2-upstream/spider2-dbt'),
        '--source-root', str(output / 'sources' / arm), '--output', str(output / 'trials' / arm),
        '--profile', 'enhanced', '--task-id', task_id, '--model', 'claude-sonnet-5',
        '--dbt-executable', str(ROOT / '.venv-spider-dbt/Scripts/dbt.exe'),
        '--module-quality-preset', 'enhanced', '--module-candidate-mode', 'off',
        '--module-context-mode', 'input_aware', '--module-input-mode', 'logical_catalog',
        '--max-model-steps', '20', '--module-max-output-tokens', '8192',
        '--module-request-timeout-seconds', '180', '--project-request-timeout-seconds', '180',
        '--scorer-timeout-seconds', '600']


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--comparison', choices=['partial_feedback', 'scope_binding'], default='partial_feedback')
    args = parser.parse_args()
    configuration = comparison_config(args.comparison)
    output = args.output.resolve()
    if not output.is_relative_to(ROOT) or output.exists():
        raise SystemExit('A fresh workspace output is required.')
    if not (ROOT / '.venv-spider-dbt/Scripts/dbt.exe').is_file():
        raise SystemExit('Local DBT is unavailable; no experiment prepared.')
    old = configuration['parent'] / 'frozen_source'
    parent = json.loads((configuration['parent'] / 'experiment_manifest.json').read_text(encoding='utf-8'))
    old_hashes = source_hashes(old)
    for name, digest in old_hashes.items():
        if parent['runtime_hashes'].get((old / name).relative_to(ROOT).as_posix()) != digest:
            raise ValueError('Archived old source is not intact: ' + name)
    changes = source_delta(old_hashes, source_hashes(ROOT / 'src'), args.comparison)
    arms = configuration['arms']
    for arm, source in zip(arms, (old, ROOT / 'src')):
        shutil.copytree(source / 'tableflow/extraction', output / 'sources' / arm / 'tableflow/extraction',
                        ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
    runtime = set((output / 'sources').rglob('*.py'))
    runtime.update((ROOT / 'src/tableflow/core').rglob('*.py'))
    runtime.update((ROOT / 'packages/tableflow-bench/extraction/src/extraction/spider2_dbt').rglob('*.py'))
    runtime.update({Path(__file__), SCRIPTS / 'run_spider2_module_trial.py',
        SCRIPTS / 'run_extraction_baseline.py',
        Path(__file__).with_name('run_feedback_pair.py'),
        Path(__file__).with_name('diagnose_four_calls.py'),
        ROOT / 'external/spider2-upstream/spider2-dbt/evaluation_suite/eval_utils.py'})
    hashes = {path.relative_to(ROOT).as_posix(): sha(path) for path in sorted(runtime)}
    write(output / 'runtime_lock.json', hashes)
    manifest = {'created_utc': datetime.now(timezone.utc).isoformat(), 'model_calls': 0,
        'paid_execution_implemented_by_this_script': False, 'paid_authorization_present': False,
        'task_id': configuration['task_id'], 'comparison_kind': args.comparison,
        'scope': 'One known-failing full-project diagnostic pair, NOT cohort validation.',
        'arms': arms, 'planned_maximum_requests_per_arm': 20, 'planned_maximum_requests_total': 40,
        'planned_infra_watchdog_seconds': 1800, 'grace': 0, 'automatic_expansion': False, 'paid_retries': 0,
        'product_changes': changes,
        'common_connector': 'Identical current connector for BOTH enhanced-profile arms.',
        'common_policy': 'enhanced flags, input_aware context, logical_catalog inputs, candidates off, native8192',
        'comparison': configuration['description'],
        'request_capture_required_for_any_later_paid_execution': True,
        'source_hashes': {arm: source_hashes(output / 'sources' / arm) for arm in arms},
        'runtime_hashes': hashes,
        'financial_scope': 'Preparation makes no gateway/model/quota request. New paid authorization is required.'}
    write(output / 'experiment_manifest.json', manifest)
    with zipfile.ZipFile(output / 'frozen_runtime.zip', 'x', zipfile.ZIP_DEFLATED) as archive:
        for name in hashes:
            archive.write(ROOT / name, name)
    proofs, plans = [], []
    for arm in arms:
        base = command(output, arm, configuration['task_id'])
        gate_output = output / 'preflight' / arm
        gate = base.copy()
        gate[gate.index('--output') + 1] = str(gate_output)
        gate.append('--preflight')
        completed = subprocess.run(gate, cwd=ROOT, capture_output=True, text=True,
            encoding='utf-8', errors='replace', timeout=240,
            env={**os.environ, 'PYTHONUTF8': '1', 'PYTHONUNBUFFERED': '1',
                 'DBT_SEND_ANONYMOUS_USAGE_STATS': 'false', 'DBT_VERSION_CHECK': 'false'})
        write(output / (arm + '_preflight_process.json'), {'returncode': completed.returncode,
            'stdout': completed.stdout, 'stderr': completed.stderr})
        if completed.returncode != 0:
            raise RuntimeError('Offline gate failed: ' + arm + '; no paid dispatch.')
        proof = gate_output / 'preflight.json'
        proofs.append(json.loads(proof.read_text(encoding='utf-8')))
        plans.append({'arm': arm, 'argv': base + ['--preflight-proof', str(proof)],
            'required_runtime_lock': str(output / 'runtime_lock.json'),
            'required_environment': {'EXTRACTION_DEV_CAPTURE_REQUESTS': '1',
                                     'EXTRACTION_DEV_CAPTURE_COMPLETIONS': '1'},
            'not_executed': True})
    fields = compare_preflight(*proofs)
    if any(sha(ROOT / name) != expected for name, expected in hashes.items()):
        raise RuntimeError('Runtime changed during preparation.')
    write(output / 'future_dispatch_plan.json', plans)
    report = {'offline_pair_ready': True, 'model_calls': 0, 'quota_queries': 0,
        'paired_fields_equal': fields, 'product_changes': changes, 'both_profiles': 'enhanced',
        'maximum_planned_requests': 40, 'paid_authorization_present': False,
        'future_dispatch_is_not_a_runner': True,
        'future_execution_requirements': ['New explicit spending approval', 'Verify all runtime hashes again',
            'Supervise both owned processes with1800s local watchdog', 'No retries, resume or extra tasks',
            'Read quota once before/after and journal every attempt including failures',
            'Stop further dispatch on upstream errors or unfinished/unknown-usage requests',
            'Use the captured-body environment flags; verify snapshot hashes before concluding'],
        'official_new_score': None}
    write(output / 'offline_gate_report.json', report)
    print(json.dumps(report, indent=2))


if __name__ == '__main__':
    main()
