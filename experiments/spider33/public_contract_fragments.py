"""Offline opt-in resolver for compatible public DBT metadata fragments."""

import argparse
from copy import deepcopy
import hashlib
import json
from pathlib import Path

import yaml

from extraction.spider2_dbt.module_context import load_public_yaml


class ConflictingMetadata(ValueError):
    pass


def _test_name(value):
    if isinstance(value, str):
        return value
    if isinstance(value, dict) and len(value) == 1:
        return next(iter(value))
    raise ConflictingMetadata('Unrecognized test declaration')


def _merge(left, right, location='model'):
    if left == right:
        return deepcopy(left)
    if left in (None, ''):
        return deepcopy(right)
    if right in (None, ''):
        return deepcopy(left)
    if isinstance(left, dict) and isinstance(right, dict):
        result = deepcopy(left)
        for key, value in right.items():
            result[key] = _merge(result[key], value, location + '.' + key) if key in result else deepcopy(value)
        return result
    if isinstance(left, list) and isinstance(right, list) and location.rsplit('.', 1)[-1] in {'tests', 'data_tests'}:
        result = deepcopy(left)
        index = {_test_name(value): value for value in left}
        if len(index) != len(left):
            raise ConflictingMetadata('Duplicate test names at ' + location)
        for value in right:
            name = _test_name(value)
            if name in index:
                if index[name] != value:
                    raise ConflictingMetadata('Conflicting test at ' + location + '.' + name)
            else:
                result.append(deepcopy(value))
                index[name] = value
        return result
    raise ConflictingMetadata('Conflicting values at ' + location)


def resolve_fragments(fragments):
    """Never pick a conflicting schema by proximity, file order, or hidden score."""
    if not fragments:
        return {'status': 'missing', 'contract': {}, 'sources': []}
    sources = [{key: row[key] for key in ('path', 'sha256')} for row in fragments]
    if len(fragments) == 1:
        return {'status': 'single', 'contract': deepcopy(fragments[0]['contract']), 'sources': sources}
    try:
        column_lists = []
        for row in fragments:
            columns = row['contract'].get('columns') or []
            if not isinstance(columns, list) or any(not isinstance(c, dict) or not isinstance(c.get('name'), str) for c in columns):
                raise ConflictingMetadata('Invalid public columns')
            names = [c['name'] for c in columns]
            if len(set(names)) != len(names):
                raise ConflictingMetadata('Duplicate column names')
            column_lists.append(names)
        # A tests-only subset must not erase the documented full field order.
        supersets = [names for names in column_lists if all(set(other) <= set(names) for other in column_lists)]
        if not supersets or any(names != supersets[0] for names in supersets):
            raise ConflictingMetadata('No unambiguous covering column declaration')
        order = supersets[0]
        contract, columns = {}, {}
        for row in fragments:
            fragment = deepcopy(row['contract'])
            for column in fragment.pop('columns', []) or []:
                name = column['name']
                columns[name] = _merge(columns.get(name, {}), column, 'column.' + name)
            contract = _merge(contract, fragment)
        if order or any('columns' in row['contract'] for row in fragments):
            contract['columns'] = [columns[name] for name in order]
        return {'status': 'compatible_fragments', 'contract': contract, 'sources': sources}
    except ConflictingMetadata as exc:
        return {'status': 'ambiguous', 'contract': {}, 'sources': sources, 'reason': str(exc)}


def public_fragments(workspace):
    root = Path(workspace).resolve()
    model_root = root / 'models'
    files = sorted({*model_root.rglob('*.yml'), *model_root.rglob('*.yaml')})
    if len(files) > 128:
        raise ValueError('Public metadata file budget exceeded')
    fragments, errors = {}, []
    for file in files:
        if file.is_symlink() or not file.resolve().is_relative_to(root) or file.stat().st_size > 200_000:
            errors.append({'path': file.relative_to(root).as_posix(), 'reason': 'unsafe_or_oversized'})
            continue
        try:
            payload = load_public_yaml(file)
        except yaml.YAMLError:
            errors.append({'path': file.relative_to(root).as_posix(), 'reason': 'invalid_yaml'})
            continue
        if not isinstance(payload, dict) or not isinstance(payload.get('models', []), list):
            continue
        source = {'path': file.relative_to(root).as_posix(), 'sha256': hashlib.sha256(file.read_bytes()).hexdigest()}
        for row in payload.get('models') or []:
            if isinstance(row, dict) and isinstance(row.get('name'), str):
                fragments.setdefault(row['name'], []).append({**source, 'contract': row})
    return fragments, errors


def audit(root, tasks):
    results, diagnostics = [], []
    for task_id in tasks:
        workspace = Path(root) / 'examples' / task_id
        fragments, errors = public_fragments(workspace)
        diagnostics.extend({'task_id': task_id, **row} for row in errors)
        for name, rows in fragments.items():
            if len(rows) < 2:
                continue
            resolution = resolve_fragments(rows)
            results.append({'task_id': task_id, 'model': name, **resolution,
                            'original_public_sql_exists': any(p.stem == name for p in (workspace / 'models').rglob('*.sql'))})
    return {'task_count': len(tasks), 'duplicate_models': len(results),
            'compatible_models': sum(r['status'] == 'compatible_fragments' for r in results),
            'ambiguous_models': sum(r['status'] == 'ambiguous' for r in results),
            'affected_tasks': sorted({r['task_id'] for r in results if r['status'] == 'compatible_fragments'}),
            'api_calls': 0, 'metadata_diagnostics': diagnostics, 'rows': results}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--cohort', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    cohort = json.loads(args.cohort.read_text(encoding='utf-8'))
    tasks = [r['task_id'] for r in cohort['jobs']]
    if len(tasks) != len(set(tasks)):
        raise ValueError('Unique tasks required')
    result = audit(args.root, tasks)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, ensure_ascii=True, indent=2), encoding='utf-8')
    print(json.dumps({k: v for k, v in result.items() if k != 'rows'}))


if __name__ == '__main__':
    main()
