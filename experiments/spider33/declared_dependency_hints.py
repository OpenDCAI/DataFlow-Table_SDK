"""Offline proposal: preserve explicit public upstream references in a worklist."""

import argparse
import hashlib
import json
from pathlib import Path
import re

from extraction.spider2_dbt.module_context import load_public_yaml

IGNORED = {'target', 'logs', '.git', '__pycache__', 'gold', 'evaluation_suite', 'submission', '_tableflow_source_bindings'}
NAME = re.compile(r'[A-Za-z_][A-Za-z0-9_]{0,127}')


def declared_references(model, *, max_names=12):
    """Normalize explicit metadata spellings, never infer source dependencies."""
    if type(max_names) is not int or not 1 <= max_names <= 12:
        raise ValueError('Bounded explicit upstream declarations required.')
    parsed = {}
    for field in ('refs', 'ref'):
        if field not in model:
            continue
        refs = model[field]
        if not isinstance(refs, list) or len(refs) > max_names:
            raise ValueError('Bounded explicit upstream declarations required.')
        names = [ref.get('name') if isinstance(ref, dict) else ref for ref in refs]
        if (any(not isinstance(name, str) or not NAME.fullmatch(name) for name in names)
                or len(names) != len({name.casefold() for name in names})):
            raise ValueError('Invalid or duplicate public dependency.')
        parsed[field] = names
    if len(parsed) == 2 and set(parsed['refs']) != set(parsed['ref']):
        raise ValueError('Conflicting explicit ref/refs declarations.')
    return next(iter(parsed.values()), []), list(parsed)


def declared_dependency_hints(workspace, schema_path, model_name, *, max_names=12):
    """Expose only declared, existing, unambiguous upstream identities.

    This is not an execution plan or a mandatory source filter. Callers must
    still resolve exact source definitions and preserve ordinary safety checks.
    """
    root = Path(workspace).resolve()
    schema = root / schema_path
    result = {'model': model_name, 'dependency_refs': [], 'candidates': [], 'unavailable': [],
              'model_calls': 0, 'used_for_live_generation': False}
    if (not schema.resolve().is_relative_to(root) or IGNORED.intersection(schema.resolve().relative_to(root).parts)
            or IGNORED.intersection(schema.relative_to(root).parts)
            or schema.is_symlink() or not schema.is_file() or schema.stat().st_size > 200000):
        raise ValueError('A bounded public model schema inside the workspace is required.')
    payload = load_public_yaml(schema)
    matches = [row for row in (payload or {}).get('models', []) if isinstance(row, dict) and row.get('name') == model_name]
    if len(matches) != 1:
        raise ValueError('One unambiguous public model declaration is required.')
    refs, fields = declared_references(matches[0], max_names=max_names)
    result['declaration_fields'] = fields
    result['schema_sha256'] = hashlib.sha256(schema.read_bytes()).hexdigest()
    seen = set()
    for name in refs:
        if not isinstance(name, str) or not NAME.fullmatch(name) or name == model_name or name.casefold() in seen:
            raise ValueError('Invalid, duplicate, or self-referential public dependency.')
        seen.add(name.casefold())
        files = [file for file in root.rglob(name + '.sql') if file.is_file()
                 and 'models' in file.relative_to(root).parts
                 and not IGNORED.intersection(file.relative_to(root).parts)
                 and not file.is_symlink() and file.resolve().is_relative_to(root)
                 and not IGNORED.intersection(file.resolve().relative_to(root).parts)
                 and file.stat().st_size <= 200000]
        if len(files) != 1:
            result['unavailable'].append({'name': name, 'reason': 'missing_or_ambiguous_public_definition'})
            continue
        file = files[0]
        result['dependency_refs'].append(name)
        result['candidates'].append({'name': name, 'path': file.relative_to(root).as_posix(),
                                    'sha256': hashlib.sha256(file.read_bytes()).hexdigest()})
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--workspace', type=Path, required=True)
    parser.add_argument('--schema-path', required=True)
    parser.add_argument('--model-name', required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    report = declared_dependency_hints(args.workspace, args.schema_path, args.model_name)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
    print(json.dumps(report))
