"""Public-metadata worklist prototype: no model, source rows or scorer inputs."""

import argparse
from collections import defaultdict, Counter
import hashlib
import json
from pathlib import Path, PureWindowsPath
import re
import yaml

from extraction.spider2_dbt.module_context import load_public_yaml

ROOT = Path(__file__).resolve().parents[2]
IGNORED = {'dbt_packages', 'target', 'logs', '.git', '__pycache__', '_tableflow_source_bindings'}


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def worklist(workspace, *, maximum_models=4):
    """List ALL missing, unambiguous public models, or abstain; never pick by score.

    This is not a verified dependency order or a promise of semantic correctness.
    No executor is installed by calling it. Original model files remain intact.
    """
    root = Path(workspace).resolve()
    sources, contracts, implementations = {}, defaultdict(list), defaultdict(list)
    result = {'status': 'unsupported', 'models': [], 'model_requests': 0,
              'dependency_order_verified': False, 'business_correctness_verified': False,
              'execution_enabled': False}
    if type(maximum_models) is not int or not 1 <= maximum_models <= 4:
        raise ValueError('Prototype is limited to one through four missing public models.')

    def metadata(file):
        if file.is_symlink() or not file.resolve().is_relative_to(root):
            raise ValueError('unsafe_public_path')
        if file.stat().st_size > 1_000_000:
            raise ValueError('public_metadata_budget')
        sources[file.relative_to(root).as_posix()] = digest(file)
        return load_public_yaml(file)

    def unresolved_configuration(value):
        return isinstance(value, dict) and any(
            not isinstance(key, str) or key.lstrip('+') in {'enabled', 'alias', 'schema', 'database'}
            or unresolved_configuration(child) for key, child in value.items())

    try:
        project = metadata(root / 'dbt_project.yml')
        if not isinstance(project, dict) or unresolved_configuration(project.get('models')):
            raise ValueError('unresolved_project_model_configuration')
        paths = project.get('model-paths', ['models'])
        if (not isinstance(paths, list) or not paths or any(not isinstance(path, str) or not path or path == '.'
                or Path(path).is_absolute() or PureWindowsPath(path).drive
                or any(part in {'.', '..', *IGNORED} for part in Path(path).parts) for path in paths)):
            raise ValueError('unsupported_model_paths')
        seen = set()
        for relative in paths:
            directory = root / relative
            if directory.is_symlink() or not directory.resolve().is_relative_to(root):
                raise ValueError('unsafe_public_path')
            for file in sorted(directory.rglob('*')):
                if not file.is_file() or IGNORED.intersection(file.relative_to(root).parts):
                    continue
                if file.suffix.lower() not in {'.sql', '.py', '.yml', '.yaml'}:
                    continue
                if file.is_symlink() or not file.resolve().is_relative_to(root):
                    raise ValueError('unsafe_public_path')
                if file.resolve() in seen:
                    raise ValueError('overlapping_model_paths')
                seen.add(file.resolve())
                if len(seen) > 1000:
                    raise ValueError('public_file_budget')
                if file.suffix.lower() in {'.sql', '.py'}:
                    if file.stat().st_size > 1_000_000:
                        raise ValueError('public_metadata_budget')
                    sources[file.relative_to(root).as_posix()] = digest(file)
                    implementations[file.stem.casefold()].append(file)
                    continue
                body = metadata(file)
                if not isinstance(body, dict) or not isinstance(body.get('models', []), list):
                    raise ValueError('invalid_model_metadata')
                for model in body.get('models', []):
                    if not isinstance(model, dict) or not isinstance(model.get('name'), str):
                        raise ValueError('invalid_model_identity')
                    config = model.get('config') or {}
                    if not isinstance(config, dict):
                        raise ValueError('invalid_model_configuration')
                    enabled = config.get('enabled', model.get('enabled', True))
                    if enabled is False:
                        continue
                    if enabled is not True or 'versions' in model or any(
                            key in config for key in ('alias', 'schema', 'database')):
                        raise ValueError('unresolved_model_configuration')
                    contracts[model['name'].casefold()].append((model, file))
        if any(len(rows) != 1 for rows in contracts.values()) or any(
                len(implementations[name]) > 1 for name in contracts):
            raise ValueError('ambiguous_model_identity')
        missing = [rows[0] for name, rows in sorted(contracts.items()) if not implementations[name]]
        if not missing:
            raise ValueError('no_missing_declared_models')
        if len(missing) > maximum_models:
            raise ValueError('whole_missing_set_exceeds_budget')
        models = []
        for model, schema in missing:
            name, columns = model['name'], model.get('columns')
            if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,127}', name):
                raise ValueError('unsupported_model_identity')
            if (not isinstance(columns, list) or not columns or any(not isinstance(column, dict)
                    or not isinstance(column.get('name'), str) or not column['name'].strip() for column in columns)):
                raise ValueError('missing_explicit_interface')
            names = [column['name'] for column in columns]
            if len({column.casefold() for column in names}) != len(names):
                raise ValueError('ambiguous_output_columns')
            target = schema.parent / (name + '.sql')
            if target.exists():
                raise ValueError('existing_target_must_not_be_replaced')
            models.append({'name': name, 'suggested_path': target.relative_to(root).as_posix(),
                           'schema_path': schema.relative_to(root).as_posix(),
                           'schema_sha256': sources[schema.relative_to(root).as_posix()],
                           'description': str(model.get('description') or ''), 'column_names': names})
        return {**result, 'status': 'candidate_worklist', 'models': models,
                'reason': 'all_missing_public_interfaces_listed_not_a_dependency_plan', 'source_hashes': sources}
    except (OSError, ValueError, yaml.YAMLError) as error:
        return {**result, 'reason': str(error)[:160], 'source_hashes': sources}


def audit_fixed62():
    # The cohort manifest supplies identifiers and provenance, never score labels
    # or reference SQL to the worklist algorithm.
    cohort = json.loads((ROOT / 'runs/spider33_20261024/provided_validation_r2/fresh_report.json').read_text(encoding='utf-8'))
    rows = []
    for item in cohort['rows']:
        public = ROOT / 'external/spider2-upstream/spider2-dbt/examples' / item['task_id']
        try:
            planned = worklist(public)
        except yaml.YAMLError:
            planned = {'status': 'unsupported', 'reason': 'unparsed_public_yaml', 'models': [], 'source_hashes': {}}
        trial = Path(item['trial_directory']).resolve()
        if not trial.is_relative_to(ROOT / 'runs/spider33_20261024/provided_validation_r2'):
            raise ValueError('Unexpected original trial path.')
        lock = json.loads((trial / 'trial_config.json').read_text(encoding='utf-8'))['public_input_hashes']
        if any(lock.get(name) != value for name, value in planned['source_hashes'].items()):
            raise ValueError('Public planning inputs differ from the original frozen trial.')
        rows.append({'task_id': item['task_id'], **planned})
    if len(rows) != 62 or len({item['task_id'] for item in rows}) != 62:
        raise ValueError('The fixed62 cohort is required.')
    return {'kind': 'public_worklist_feasibility_not_execution_or_accuracy', 'rows': rows,
            'counts': dict(Counter(row['status'] for row in rows)),
            'reasons': dict(Counter(row['reason'] for row in rows)), 'model_requests': 0, 'api_cost_usd': 0,
            'original_source_locks_verified': True, 'scorer_data_used_for_planning': False,
            'historical_results_merged': False}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--audit-fixed62', action='store_true', required=True)
    parser.parse_args()
    output = ROOT / 'runs/spider33_20261025/public_worklist_feasibility_r1.json'
    if output.exists():
        raise ValueError('Do not overwrite a previous audit.')
    report = audit_fixed62()
    output.write_text(json.dumps(report, indent=2), encoding='utf-8')
    print(json.dumps({key: report[key] for key in ('counts', 'reasons', 'model_requests', 'api_cost_usd')}))
