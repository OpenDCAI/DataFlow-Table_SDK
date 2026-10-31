"""Offline public-metadata replay; action intent is not proven write success."""

import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path, PurePosixPath, PureWindowsPath
import shutil
import sys
import tempfile
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT / 'packages/tableflow-bench/extraction/src')]


def safe_yaml_name(value):
    if not isinstance(value, str):
        return None
    value = value.replace('\\', '/')
    path = PurePosixPath(value)
    if (path.anchor or PureWindowsPath(value).anchor or '..' in path.parts or not path.parts
            or path.parts[0] != 'models' or path.suffix.lower() not in {'.yml', '.yaml'}):
        return None
    return path.as_posix()


def contract_names(contract):
    return [column['name'] for column in contract.get('columns') or []
            if isinstance(column, dict) and column.get('name')]


def audit_trial(trial, benchmark):
    from extraction.spider2_dbt.module_adapter import model_contract
    summary = json.loads((trial / 'summary.json').read_text(encoding='utf-8'))
    task = summary['task_id']
    workspace = benchmark / 'examples' / task
    calls = summary['record']['metadata'].get('extraction_module_calls') or []
    modeled = {row['model_path'].replace('\\', '/') for row in calls}
    decisions = trial / 'module-artifacts/project_decisions.jsonl'
    if not decisions.is_file():
        return []
    rows, seen, edits = [], set(), {}
    with tempfile.TemporaryDirectory(prefix='public-contract-intent-') as folder:
        overlay = Path(folder)
        for source in (workspace / 'models').rglob('*'):
            if source.suffix.lower() not in {'.yml', '.yaml'} or not source.is_file():
                continue
            if not source.resolve().is_relative_to(workspace.resolve()) or source.stat().st_size > 200000:
                continue
            relative = source.relative_to(workspace)
            destination = overlay / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, destination)
        for line in decisions.read_text(encoding='utf-8').splitlines():
            action = json.loads(line)['decision']
            values = action.get('arguments') or {}
            if action['action'] != 'write_file':
                continue
            name = values.get('path', '').replace('\\', '/')
            if name in modeled and name not in seen:
                seen.add(name)
                initial = model_contract(workspace, workspace / name)
                reconstructed = model_contract(overlay, overlay / name)
                before, after = contract_names(initial), contract_names(reconstructed)
                rows.append({'task_id': task, 'model_path': name, 'trial': str(trial.relative_to(ROOT)),
                    'original_required_columns': before, 'reconstructed_required_columns': after,
                    'columns_changed': before != after,
                    'description_changed': initial.get('description') != reconstructed.get('description'),
                    'prior_yaml_action_hashes': dict(edits),
                    'reconstructed_contract_sha256': hashlib.sha256(json.dumps(reconstructed,
                        sort_keys=True).encode()).hexdigest(),
                    'write_success_verified': False,
                    'limitation': 'Saved actions establish proposed YAML edits, not successful writes or exact historical API kwargs.'})
            yaml_name = safe_yaml_name(name)
            content = values.get('content')
            if yaml_name and isinstance(content, str) and len(content.encode('utf-8')) <= 200000:
                path = overlay / yaml_name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content, encoding='utf-8')
                edits[yaml_name] = hashlib.sha256(content.encode()).hexdigest()
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    destination = args.output.resolve()
    if not destination.is_relative_to(ROOT) or destination.exists():
        raise SystemExit('Use a fresh artifact; no overwrites.')
    benchmark = ROOT / 'external/spider2-upstream/spider2-dbt'
    cohort = ROOT / 'runs/spider33_20261022/frozen_cohort_r1/cohort'
    trials = sorted(file.parent for file in cohort.glob('*/trial/summary.json'))
    trials += [ROOT / 'runs/spider33_20261022/input_aware_pilot_r1/pilot/tickit002__enhanced/trial',
               ROOT / 'runs/spider_generalization_20261021_teacher/paired_formal_direct180_r1_remaining/marketo001__enhanced/trial']
    with patch('requests.sessions.Session.request', side_effect=AssertionError('Offline audit forbids network')):
        rows = [row for trial in trials for row in audit_trial(trial, benchmark)]
    counts = {'model_calls': 0, 'model_api_cost_usd': 0, 'module_first_writes': len(rows),
        'columns_changed': sum(row['columns_changed'] for row in rows),
        'empty_to_nonempty': sum(not row['original_required_columns'] and bool(row['reconstructed_required_columns']) for row in rows),
        'description_changed': sum(row['description_changed'] for row in rows),
        'formal_scores_modified': False, 'quality_improvement_verified': False}
    result = {**counts, 'rows': rows,
        'scope': 'Reconstructed public metadata intent only; not a full historical replay or proof of actual request contents.'}
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(json.dumps(result, indent=2), encoding='utf-8')
    print(json.dumps(counts))
    for row in rows:
        if row['task_id'] in {'tickit002', 'marketo001'}:
            print(json.dumps(row))


if __name__ == '__main__':
    main()
