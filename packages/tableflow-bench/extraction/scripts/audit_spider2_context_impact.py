"""Offline, score-blind audit of which trajectories need new public context."""

import argparse
import hashlib
import json
from pathlib import Path
import shutil
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT / 'packages/tableflow-bench/extraction/src'))


def read(path):
    return json.loads(path.read_text(encoding='utf-8-sig'))


def audit(trial, public_root):
    from extraction.spider2_dbt.module_context import logical_dependency_context

    summary, config = read(trial / 'summary.json'), read(trial / 'trial_config.json')
    record = summary['record']
    reasons, checks = ['question_documentation_routing_changed'], []
    if record.get('error_class') == 'infra_failure' or any(row.get('error') for row in summary['score']['rows']):
        reasons.append('infrastructure_or_scorer_failure')
    policy = config.get('module_generation_policy') or {}
    if (policy.get('effective_max_output_tokens') != 8192 or policy.get('module_request_timeout_seconds') != 180
            or config.get('scorer_timeout_seconds') != 180 or config['shared_model_request_limit'] != 20):
        reasons.append('different_operating_policy')
    source = Path(config['source_root'])
    actual = {str(file.relative_to(source)): hashlib.sha256(file.read_bytes()).hexdigest()
              for file in (source / 'tableflow/extraction').rglob('*.py')}
    if actual != config['sources'] or record['metadata'].get('module_source_hashes') != config['sources']:
        reasons.append('product_source_changed_or_unverified')
    project = public_root / 'examples' / config['task_id']
    if not config.get('public_input_hashes'):
        reasons.append('missing_original_input_hashes')
    for relative, expected in config.get('public_input_hashes', {}).items():
        file = project / relative
        if not file.resolve().is_relative_to(project.resolve()) or not file.is_file():
            reasons.append('public_input_missing:' + relative)
            break
        with file.open('rb') as handle:
            digest = hashlib.file_digest(handle, 'sha256').hexdigest()
        if digest != expected:
            reasons.append('public_input_changed:' + relative)
            break
    decisions_file = trial / 'module-artifacts/project_decisions.jsonl'
    decisions = [json.loads(line)['decision'] for line in decisions_file.read_text(encoding='utf-8').splitlines()] if decisions_file.is_file() else []
    writes = [row['arguments'] for row in decisions if row['action'] == 'write_file'
              and str(row['arguments'].get('path', '')).lower().endswith('.sql')
              and '_tableflow_source_bindings' not in str(row['arguments'].get('path', ''))]
    if any(row['action'] == 'write_file' and str(row['arguments'].get('path', '')).replace('\\', '/') == 'dbt_project.yml' for row in decisions):
        reasons.append('project_variable_edits_require_recheck')
    calls = record['metadata'].get('extraction_module_calls') or []
    if len(writes) != len(calls):
        reasons.append('sql_write_and_module_call_trace_mismatch')
    with tempfile.TemporaryDirectory(prefix='spider-context-impact-') as directory:
        workspace = Path(directory)
        for file in project.rglob('*'):
            if not file.is_file() or file.suffix.lower() not in {'.sql', '.yml', '.yaml'}:
                continue
            relative = file.relative_to(project)
            if {'target', 'logs', '.git', '__pycache__'}.intersection(relative.parts):
                continue
            target = workspace / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(file, target)
        # A conservative superset of provided/current model names prevents
        # falsely declaring a trajectory unaffected by a later-created model.
        artifacts = trial / 'module-artifacts/sql'
        for file in artifacts.rglob('*.sql'):
            target = workspace / file.relative_to(artifacts)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(file, target)
        for call, write in zip(calls, writes):
            path = str(write['path']).replace('\\', '/')
            if path != call['model_path'].replace('\\', '/'):
                reasons.append('module_call_path_mismatch')
                continue
            bindings = {row['alias']: () for row in call['source_bridge']}
            context = logical_dependency_context(workspace, str(write.get('content') or ''), bindings)
            checks.append({'model_path': path, 'additional_context_needed': bool(context),
                           'definition_files': [row['path'] for row in context.get('definitions', [])],
                           'variable_names': sorted(context.get('public_dbt_vars', {})),
                           'source_mappings': len(context.get('public_sources', [])),
                           'truncated': context.get('truncated', False)})
            if context:
                reasons.append('public_dependency_context_added:' + path)
    return {'task_id': config['task_id'], 'profile': config['profile'], 'trial': str(trial.resolve()),
            'reusable_without_new_model_calls': not reasons, 'reasons': reasons, 'module_checks': checks,
            'selection_policy': 'Source/input/policy and context-impact checks only; correctness is not a selection criterion.'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run', type=Path, required=True)
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    rows = [audit(file.parent, args.root.resolve()) for file in sorted(args.run.glob('*/trial/summary.json'))]
    report = {'model_calls': 0, 'audited': len(rows),
              'reusable': sum(row['reusable_without_new_model_calls'] for row in rows), 'rows': rows}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2), encoding='utf-8')
    print(json.dumps({'audited': report['audited'], 'reusable': report['reusable'],
                      'jobs': [{'task': r['task_id'], 'profile': r['profile'], 'reuse': r['reusable_without_new_model_calls'],
                                'reasons': r['reasons']} for r in rows]}))


if __name__ == '__main__':
    main()
