"""Consolidate compatible DBT patches in an isolated workspace, without SQL edits."""

from copy import deepcopy
import hashlib
import json
from pathlib import Path
import uuid

import yaml

from public_contract_fragments import resolve_fragments


class UnsafeMetadata(ValueError):
    pass


class StrictLoader(yaml.SafeLoader):
    pass


def _mapping(loader, node, deep=False):
    result = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if not isinstance(key, (str, int, float, bool)) or key in result:
            raise UnsafeMetadata('Duplicate or unsupported YAML mapping key')
        result[key] = loader.construct_object(value_node, deep=deep)
    return result


StrictLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _mapping)


def digest(content):
    return hashlib.sha256(content).hexdigest()


def strict_yaml(content):
    if b'{%' in content or b'{#' in content:
        raise UnsafeMetadata('Jinja control flow requires its original document scope')
    if any(isinstance(token, (yaml.tokens.AnchorToken, yaml.tokens.AliasToken)) for token in yaml.scan(content)):
        raise UnsafeMetadata('Anchored YAML requires its original document scope')
    return yaml.load(content, Loader=StrictLoader)


def plan(workspace):
    root = Path(workspace).resolve()
    files = sorted({*(root / 'models').rglob('*.yml'), *(root / 'models').rglob('*.yaml')})
    if len(files) > 128:
        raise UnsafeMetadata('Metadata file budget exceeded')
    documents, fragments, original, diagnostics = {}, {}, {}, []
    for file in files:
        name = file.relative_to(root).as_posix()
        if file.is_symlink() or not file.resolve().is_relative_to(root) or file.stat().st_size > 200_000:
            diagnostics.append({'path': name, 'reason': 'unsafe_or_oversized'})
            continue
        content = file.read_bytes()
        try:
            document = strict_yaml(content)
        except (yaml.YAMLError, UnsafeMetadata) as error:
            diagnostics.append({'path': name, 'reason': type(error).__name__})
            continue
        if not isinstance(document, dict) or not isinstance(document.get('models', []), list):
            continue
        documents[name], original[name] = document, content
        for index, model in enumerate(document.get('models', [])):
            if not isinstance(model, dict) or not isinstance(model.get('name'), str):
                continue
            fragments.setdefault(model['name'], []).append({'path': name, 'index': index,
                'sha256': digest(content), 'contract': model})
    resolutions, selected = [], {}
    for name, rows in sorted(fragments.items()):
        if len(rows) < 2:
            continue
        resolution = resolve_fragments(rows)
        receipt = {'model': name, **{k: v for k, v in resolution.items() if k != 'contract'}}
        if resolution['status'] == 'compatible_fragments':
            anchor = min(rows, key=lambda row: (-len(row['contract'].get('columns') or []), row['path'], row['index']))
            receipt['anchor'] = {'path': anchor['path'], 'index': anchor['index']}
            selected[name] = (anchor, resolution['contract'])
        resolutions.append(receipt)
    changes = []
    for name, original_document in documents.items():
        document = deepcopy(original_document)
        output_models = []
        touched = False
        for index, model in enumerate(document.get('models', [])):
            model_name = model.get('name') if isinstance(model, dict) else None
            if model_name not in selected:
                output_models.append(model)
                continue
            anchor, contract = selected[model_name]
            touched = True
            if (name, index) == (anchor['path'], anchor['index']):
                output_models.append(deepcopy(contract))
        if not touched:
            continue
        document['models'] = output_models
        if document == original_document:
            continue
        content = yaml.safe_dump(document, sort_keys=False, allow_unicode=True).encode('utf-8')
        if strict_yaml(content) != document:
            raise UnsafeMetadata('Serialization changed YAML values')
        changes.append({'path': name, 'before_sha256': digest(original[name]), 'after_sha256': digest(content),
                        'content': content.decode('utf-8')})
    return {'scope': 'Compatible public model declarations only; not a SQL or semantic-answer repair.',
            'model_calls': 0, 'sql_modified': False, 'models': resolutions, 'diagnostics': diagnostics, 'files': changes}


def _replace(path, content):
    temporary = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    try:
        temporary.write_bytes(content)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def apply(workspace, prepared, audit_directory):
    root, audit = Path(workspace).resolve(), Path(audit_directory).resolve()
    if audit.is_relative_to(root):
        raise UnsafeMetadata('Backups must be outside the DBT project')
    originals = {}
    for item in prepared['files']:
        file = root / item['path']
        if file.suffix not in {'.yml', '.yaml'} or file.is_symlink() or not file.resolve().is_relative_to(root / 'models'):
            raise UnsafeMetadata('Unsafe or non-metadata write')
        content = file.read_bytes()
        if digest(content) != item['before_sha256']:
            raise UnsafeMetadata('Metadata changed after planning')
        if digest(item['content'].encode()) != item['after_sha256']:
            raise UnsafeMetadata('Planned output hash mismatch')
        originals[item['path']] = content
    audit.mkdir(parents=True, exist_ok=False)
    for name, content in originals.items():
        backup = audit / 'original' / name
        backup.parent.mkdir(parents=True, exist_ok=True)
        backup.write_bytes(content)
    receipt = {key: value for key, value in prepared.items() if key != 'files'}
    receipt['files'] = [{key: value for key, value in item.items() if key != 'content'} for item in prepared['files']]
    receipt['status'] = 'prepared'
    (audit / 'receipt.json').write_text(json.dumps(receipt, indent=2), encoding='utf-8')
    changed = []
    try:
        for item in prepared['files']:
            file = root / item['path']
            if digest(file.read_bytes()) != item['before_sha256']:
                raise UnsafeMetadata('Concurrent metadata change detected')
            _replace(file, item['content'].encode('utf-8'))
            changed.append(item)
        receipt['status'] = 'applied'
    except Exception:
        for item in reversed(changed):
            file = root / item['path']
            if digest(file.read_bytes()) != item['after_sha256']:
                raise UnsafeMetadata('Concurrent change prevents safe rollback')
            _replace(file, originals[item['path']])
        receipt['status'] = 'rolled_back'
        raise
    finally:
        (audit / 'receipt.json').write_text(json.dumps(receipt, indent=2), encoding='utf-8')
    return receipt
