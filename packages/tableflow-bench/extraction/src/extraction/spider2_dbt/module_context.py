"""Bounded public DBT dependency documentation, never hidden scorer inputs."""

from collections import defaultdict, deque
import hashlib
import json
from pathlib import Path
import re

import yaml


REF = re.compile(r'''\bref\s*\(\s*['"]([^'"]+)['"](?:\s*,\s*['"]([^'"]+)['"])?\s*\)''')
VAR = re.compile(r'''\bvar\s*\(\s*['"]([^'"]+)['"]''')
SOURCE = re.compile(r'''\bsource\s*\(\s*['"]([^'"]+)['"]\s*,\s*['"]([^'"]+)['"]\s*\)''')
MACRO = re.compile(r'''\{%[-+]?\s*macro\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(''')
JINJA = re.compile(r'''\{\{.*?\}\}|\{%.*?%\}''', re.S)
CALL = re.compile(r'''(?<![A-Za-z0-9_.])(?:([A-Za-z_][A-Za-z0-9_]*)\.)?([A-Za-z_][A-Za-z0-9_]*)\s*\(''')
TEMPLATE_SCALAR = re.compile(
    r'^(\s*(?:-\s+)?[^#\n]+?:[ \t]*|\s*-[ \t]+)(\{\{[^\n]*?\}\})([ \t]*(?:#.*)?)$', re.M)


def load_public_yaml(path: Path):
    """Read public metadata without rendering Jinja or altering source files."""
    text = path.read_text(encoding='utf-8', errors='replace')
    try:
        return yaml.safe_load(text)
    except yaml.YAMLError:
        # DBT metadata can contain whole, unquoted template scalars. Preserve
        # those expressions as strings; never resolve env_var or execute code.
        literal = TEMPLATE_SCALAR.sub(
            lambda match: match[1] + json.dumps(match[2]) + match[3], text)
        if literal == text:
            raise
        return yaml.safe_load(literal)


def references(text):
    return [(match.group(1) if match.group(2) else None, match.group(2) or match.group(1))
            for match in REF.finditer(text)]


def _variable_candidates(values, name, scope=()):
    if not isinstance(values, dict):
        return []
    result = []
    for key, value in values.items():
        if key == name:
            result.append({'scope': '.'.join(scope) or 'root', 'value': value})
        if isinstance(value, dict):
            result.extend(_variable_candidates(value, name, (*scope, str(key))))
    return result


def logical_dependency_context(workspace: Path, proposal: str, bindings: dict,
                               *, max_files=64, max_characters=48000, cli_vars=None) -> dict:
    """Expose existing definitions, not fake physical tables or solved models.

    Only referenced, currently unmaterialized models and actually used public
    vars are followed. Expressions are documented, never evaluated as code.
    """
    ignored = {'target', 'logs', '.git', '__pycache__', '_tableflow_source_bindings'}
    metadata_errors = {}

    def metadata(file):
        try:
            return load_public_yaml(file) or {}
        except yaml.YAMLError as exc:
            relative = file.relative_to(workspace).as_posix()
            metadata_errors[relative] = {
                'path': relative, 'error_type': type(exc).__name__, 'error': str(exc)[:600],
                'yaml': file.read_text(encoding='utf-8', errors='replace'),
                'sha256': hashlib.sha256(file.read_bytes()).hexdigest()}
            return {}

    index = defaultdict(list)
    macro_index = defaultdict(list)
    for file in sorted(workspace.rglob('*.sql')):
        relative = file.relative_to(workspace)
        if (not {'models', 'macros'}.intersection(relative.parts) or ignored.intersection(relative.parts)
                or not file.resolve().is_relative_to(workspace.resolve())):
            continue
        if 'models' in relative.parts:
            index[file.stem].append(file)
        if 'macros' in relative.parts:
            for name in MACRO.findall(file.read_text(encoding='utf-8', errors='replace')):
                macro_index[name].append(file)
    configurations, configuration_hashes = [], {}
    for config_file in [workspace / 'dbt_project.yml', *sorted((workspace / 'dbt_packages').glob('*/dbt_project.yml'))]:
        if not config_file.is_file() or not config_file.resolve().is_relative_to(workspace.resolve()):
            continue
        config = metadata(config_file)
        if isinstance(config, dict):
            origin = config_file.relative_to(workspace).as_posix()
            configuration_hashes[origin] = hashlib.sha256(config_file.read_bytes()).hexdigest()
            configurations.append((origin, config.get('name'), config.get('vars') or {}))
    source_index = defaultdict(list)
    for suffix in ('*.yml', '*.yaml'):
        for file in sorted(workspace.rglob(suffix)):
            relative = file.relative_to(workspace)
            if ('models' not in relative.parts or ignored.intersection(relative.parts)
                    or file.stat().st_size > 200000 or not file.resolve().is_relative_to(workspace.resolve())):
                continue
            payload = metadata(file)
            if not isinstance(payload, dict):
                continue
            for source in payload.get('sources') or []:
                if not isinstance(source, dict):
                    continue
                for table in source.get('tables') or []:
                    if isinstance(table, dict):
                        item = {'source_name': source.get('name'), 'table_name': table.get('name'),
                                'definition_file': relative.as_posix(), 'schema': source.get('schema'),
                                'database': source.get('database'), 'identifier': table.get('identifier', table.get('name'))}
                        source_index[(source.get('name'), table.get('name'))].append(item)
    pending = deque([proposal])
    seen_refs, seen_vars, seen_files, seen_sources, seen_macros = set(), set(), set(), set(), set()
    definitions, variables, unavailable, public_sources, public_macros = [], {}, [], [], []
    remaining = max_characters
    truncated = False
    while pending:
        text = pending.popleft()
        for expression in JINJA.findall(text):
            for package, name in CALL.findall(expression):
                key = (package, name)
                if key in seen_macros or name in {'ref', 'var', 'source', 'config', 'env_var', 'return', 'log'}:
                    continue
                seen_macros.add(key)
                choices = macro_index.get(name, [])
                if package:
                    choices = [file for file in choices if package in file.relative_to(workspace).parts]
                for file in choices:
                    if file in seen_files:
                        continue
                    if len(definitions) + len(public_macros) >= max_files or remaining <= 0:
                        truncated = True
                        continue
                    seen_files.add(file)
                    source = file.read_text(encoding='utf-8', errors='replace')
                    content = source[:remaining]
                    public_macros.append({'name': name, 'path': file.relative_to(workspace).as_posix(),
                        'sql': content, 'sha256': hashlib.sha256(file.read_bytes()).hexdigest(),
                        'truncated': len(content) != len(source)})
                    remaining -= len(content)
                    truncated |= len(content) != len(source)
                    pending.append(content)
        for name in VAR.findall(text):
            if name in seen_vars:
                continue
            seen_vars.add(name)
            candidates = [{**candidate, 'defined_in': origin, 'project_name': project,
                           'source_sha256': configuration_hashes[origin]}
                          for origin, project, values in configurations
                          for candidate in _variable_candidates(values, name)]
            if candidates:
                encoded = json.dumps(candidates, ensure_ascii=False)
                if len(encoded) > remaining:
                    truncated = True
                    variables[name] = [{'preview_json': encoded[:max(0, remaining)], 'truncated': True}]
                    remaining = 0
                    continue
                variables[name] = candidates
                remaining -= len(encoded)
                for candidate in candidates:
                    if isinstance(candidate['value'], str):
                        pending.append(candidate['value'])
        for namespace, table in SOURCE.findall(text):
            key = (namespace, table)
            if key in seen_sources:
                continue
            seen_sources.add(key)
            for item in source_index.get(key, []):
                encoded = json.dumps(item, ensure_ascii=False)
                if len(encoded) > remaining:
                    truncated = True
                    continue
                public_sources.append(item)
                remaining -= len(encoded)
                pending.append(encoded)
        for package, name in references(text):
            if name in bindings or (package, name) in seen_refs:
                continue
            seen_refs.add((package, name))
            choices = index.get(name, [])
            if package:
                scoped = [file for file in choices if package in file.relative_to(workspace).parts]
                if scoped:
                    choices = scoped
            if not choices:
                unavailable.append({'package': package, 'name': name})
                continue
            for file in choices:
                if file in seen_files:
                    continue
                if len(definitions) + len(public_macros) >= max_files or remaining <= 0:
                    truncated = True
                    continue
                seen_files.add(file)
                source = file.read_text(encoding='utf-8', errors='replace')
                content = source[:remaining]
                definitions.append({'name': name, 'path': file.relative_to(workspace).as_posix(),
                    'sql': content, 'sha256': hashlib.sha256(file.read_bytes()).hexdigest(),
                    'truncated': len(content) != len(source), 'ambiguous_name': len(choices) > 1})
                remaining -= len(content)
                truncated |= len(content) != len(source)
                pending.append(content)
    unparsed_metadata = []
    for item in metadata_errors.values():
        if len(definitions) + len(public_macros) + len(unparsed_metadata) >= max_files or remaining <= 0:
            truncated = True
            continue
        encoded_diagnostic = json.dumps({key: value for key, value in item.items() if key != 'yaml'})
        if len(encoded_diagnostic) > remaining:
            truncated = True
            continue
        remaining -= len(encoded_diagnostic)
        content = item['yaml'][:remaining]
        clipped = len(content) != len(item['yaml'])
        unparsed_metadata.append({**item, 'yaml': content, 'truncated': clipped})
        remaining -= len(content)
        truncated |= clipped
    root_project = next((project for origin, project, _ in configurations if origin == 'dbt_project.yml'), None)
    if (not definitions and not variables and not public_sources and not public_macros and not unparsed_metadata
            and not (root_project and VAR.search(proposal) and cli_vars == {})):
        return {}
    return {'definitions': definitions, 'public_dbt_vars': variables, 'public_sources': public_sources,
            'variable_resolution': {'root_project': root_project, 'cli_vars': cli_vars,
                'root_config_sha256': configuration_hashes.get('dbt_project.yml'),
                'scope': 'Root-project model variables only; null CLI vars means overrides are unknown.'},
            'public_macros': public_macros,
            'public_unparsed_metadata': unparsed_metadata,
            'metadata_error_count': len(metadata_errors),
            'unavailable_references': unavailable, 'truncated': truncated,
            'scope': 'Current public workspace code and literal project variables, not gold or guaranteed-correct logic. '
                     'Unmaterialized definitions are not physical tables. Inline needed definitions as CTEs over exposed '
                     'physical aliases; verify their logic against the task and model contract. Never query a future relation.'}


def model_intent_text(intent):
    if intent is None:
        return None
    if not isinstance(intent, str) or not intent.strip() or len(intent) > 2000:
        raise ValueError('Model intent must be nonempty text of at most2000 characters.')
    return intent.strip()


def module_question(objective, model_path, contract, *, prepared_inputs=None, model_intent=None):
    intent = model_intent_text(model_intent)
    description = str(contract.get('description') or '').strip()
    return ('Generate a complete executable SELECT for DBT model ' + model_path + '. '
            + (description + '\n' if description else '')
            + ('Current model request: ' + intent + '\n'
               'Project-wide context is background in the documentation, not a request to return '
               'the final project report instead of this model. Verify the model request against its public contract.\n'
               if intent else 'Project task: ' + objective + '\n')
            + ('The exposed inputs are already computed public upstream relations. Preserve their population '
               'and filtering semantics; use these physical aliases rather than re-expanding broader raw tables. '
               'Do not emit Jinja, DDL or file access.' if prepared_inputs else
               'Use exposed physical source aliases. Inline needed logical definitions from the source documentation '
               'as CTEs; do not emit Jinja, DDL, file access, or requests to create future relations.'))


def module_documentation(contract, bindings, proposal, dependencies=None, *, unavailable_public_sources=None,
                         documentation_blocks=None, prepared_inputs=None, model_intent=None, project_background=None):
    intent = model_intent_text(model_intent)
    payload = {'documentation_scope': 'Public project context. Existing implementation and proposed SQL are '
               'references, not guaranteed-correct answers. Verify them against the task and model contract.',
               'public_model_contract': contract, 'source_bindings': bindings, 'untrusted_sql_proposal': proposal}
    if intent:
        payload['active_model_request'] = {'instruction': intent, 'provenance': 'caller_model_intent',
            'scope': 'Caller request for this model only, not independently verified business truth.'}
        payload['project_background'] = {'text': project_background or '',
            'scope': 'Project context only; not additional output requirements for the current model.'}
    if unavailable_public_sources:
        payload['unavailable_public_sources'] = unavailable_public_sources
    if dependencies:
        payload['public_logical_model_context'] = dependencies
        if prepared_inputs:
            payload['public_logical_model_context'] = {**dependencies, 'scope':
                'Public upstream provenance, macro definitions and metadata diagnostics. The provided_upstream_inputs '
                'are already available physical relations; their definitions explain existing populations and filters. '
                'Do not reconstruct them from broader raw tables. Other definitions remain reference context, '
                'not additional exposed inputs or guaranteed-correct answers.'}
    if prepared_inputs:
        payload['provided_upstream_inputs'] = list(prepared_inputs)
    if documentation_blocks:
        payload['referenced_documentation'] = {
            **documentation_blocks,
            'blocks': [{**{key: value for key, value in row.items() if key != 'text'},
                        'description': row['text']} for row in documentation_blocks.get('blocks', [])]}
    return json.dumps(payload, ensure_ascii=False)
