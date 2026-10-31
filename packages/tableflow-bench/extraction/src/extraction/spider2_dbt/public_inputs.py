"""Translate a literal public input graph, without evaluating Jinja or SQL answers."""

import ast
import re
from uuid import uuid4
from sqlglot.errors import ParseError


EXPRESSION = re.compile(r'\{\{(.*?)\}\}', re.S)


def quote(value):
    return '"' + value.replace('"', '""') + '"'


def _bare_relation(value):
    import duckdb
    try:
        duckdb.extract_statements('SELECT * FROM ' + value)
    except duckdb.ParserException as exc:
        raise ValueError('Variable value is not a valid unquoted relation identifier.') from exc
    return quote(value)


def _inside_sql_text(text):
    state, index = None, 0
    while index < len(text):
        if state == '--':
            if text[index] == '\n':
                state = None
        elif state == '/*':
            if text.startswith('*/', index):
                state = None
                index += 1
        elif state:
            if text[index] == state:
                if text[index:index + 2] == state * 2:
                    index += 1
                else:
                    state = None
        elif text.startswith('--', index):
            state = '--'
            index += 1
        elif text.startswith('/*', index):
            state = '/*'
            index += 1
        elif text[index] in "'\"`":
            state = text[index]
        index += 1
    return state is not None


def public_input_references(text):
    """List literal template references, not commented or quoted lookalikes."""
    if re.search(r'\$(?:[A-Za-z_][A-Za-z0-9_]*)?\$', text):
        # This scanner does not implement dollar-quoted dialects. No inferred
        # edge is safer than treating a string body as an actual dependency.
        return []
    references = set()
    for match in EXPRESSION.finditer(text):
        if _inside_sql_text(text[:match.start()]):
            continue
        try:
            call = ast.parse(match.group(1).strip(), mode='eval').body
            if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Name) or call.keywords:
                continue
            args = [ast.literal_eval(argument) for argument in call.args]
            if not all(isinstance(value, str) for value in args):
                continue
            if call.func.id == 'ref' and len(args) in {1, 2}:
                references.add('.'.join(args))
            elif call.func.id == 'source' and len(args) == 2:
                references.add('source:' + '.'.join(args))
        except (SyntaxError, ValueError, TypeError):
            continue
    return sorted(references)


def _root_variable_values(context):
    resolution = context.get('variable_resolution') or {}
    project = resolution.get('root_project')
    if not isinstance(project, str) or not project or resolution.get('cli_vars') != {}:
        return None
    result = {}
    for name, candidates in (context.get('public_dbt_vars') or {}).items():
        if any(row.get('truncated') for row in candidates):
            raise ValueError('Truncated public variable evidence cannot be resolved.')
        candidates = [row for row in candidates if row.get('defined_in') == 'dbt_project.yml'
                      and row.get('scope') in {'root', project} and not row.get('truncated')]
        scoped = [row for row in candidates if row['scope'] == project]
        choices = scoped or [row for row in candidates if row['scope'] == 'root']
        if len(choices) > 1:
            raise ValueError('Ambiguous public relation variable: ' + name)
        if len(choices) == 1:
            result[name] = choices[0]['value']
    return result


def compile_public_select(text, bindings, source_mappings, *, relation_variables=None, _variable_stack=(),
                          _as_relation_expression=False):
    """Support only literal ref/source/config calls; never run a template engine."""
    if any(marker in text for marker in ('{%', '{#', '$$')):
        raise ValueError('Control-flow, comments and dynamic templates require the normal project path.')
    pieces, position, variable_markers = [], 0, {}
    for match in EXPRESSION.finditer(text):
        pieces.append(text[position:match.start()])
        if _inside_sql_text(''.join(pieces)):
            raise ValueError('Templates embedded in SQL literals or comments are not supported.')
        try:
            expression = ast.parse(match.group(1).strip(), mode='eval').body
        except SyntaxError as exc:
            raise ValueError('Unsupported public template expression.') from exc
        if not isinstance(expression, ast.Call) or not isinstance(expression.func, ast.Name):
            raise ValueError('Only literal public input calls are supported.')
        name = expression.func.id
        if name == 'config':
            if expression.args or any(keyword.arg not in {'materialized', 'bind', 'alias', 'schema', 'database',
                                                          'tags', 'enabled', 'persist_docs', 'meta',
                                                          'partition_by', 'cluster_by'}
                                      for keyword in expression.keywords):
                raise ValueError('Configuration side effects are not supported.')
            config = {keyword.arg: ast.literal_eval(keyword.value) for keyword in expression.keywords}
            if config.get('enabled') is False or config.get('materialized') == 'incremental':
                raise ValueError('Disabled and incremental inputs require the normal project path.')
            replacement = ''
        elif name == 'var':
            if (relation_variables is None or expression.keywords or not 1 <= len(expression.args) <= 2):
                raise ValueError('Public relation variables require explicit unambiguous project scope and no CLI overrides.')
            arguments = [ast.literal_eval(argument) for argument in expression.args]
            variable = arguments[0]
            if not isinstance(variable, str) or variable in _variable_stack or len(_variable_stack) >= 16:
                raise ValueError('Invalid, cyclic or excessive public relation variable.')
            if variable in relation_variables:
                value = relation_variables[variable]
                if not isinstance(value, str):
                    raise ValueError('Only relation-valued public variables are supported.')
                nested = EXPRESSION.fullmatch(value.strip())
                if nested:
                    call = ast.parse(nested[1].strip(), mode='eval').body
                    if (not isinstance(call, ast.Call) or not isinstance(call.func, ast.Name)
                            or call.func.id not in {'ref', 'source', 'var'}):
                        raise ValueError('Relation variables may contain only a complete ref/source/var expression.')
                    replacement = compile_public_select(value, bindings, source_mappings,
                        relation_variables=relation_variables, _variable_stack=(*_variable_stack, variable),
                        _as_relation_expression=True).strip()
                elif re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', value):
                    replacement = _bare_relation(value)
                else:
                    raise ValueError('Variable is not a statically declared relation reference.')
            elif len(arguments) == 2 and isinstance(arguments[1], str) and re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', arguments[1]):
                # dbt 1.9 Var renders configured strings, but returns the default
                # argument unchanged. Never recursively render a template default.
                replacement = _bare_relation(arguments[1])
            else:
                raise ValueError('Missing public relation variable or unsupported default.')
            if not _as_relation_expression:
                marker = '__tableflow_var_' + uuid4().hex
                variable_markers[marker] = replacement
                replacement = marker
        else:
            arguments = [ast.literal_eval(argument) for argument in expression.args]
            if expression.keywords or any(not isinstance(argument, str) for argument in arguments):
                raise ValueError('Input references must be literal strings.')
            if name == 'ref' and len(arguments) == 1:
                replacement = quote(arguments[0])
            elif name == 'source' and len(arguments) == 2:
                aliases = set()
                for mapping in source_mappings:
                    if (mapping.get('source_name'), mapping.get('table_name')) != tuple(arguments):
                        continue
                    if mapping.get('database'):
                        raise ValueError('Cross-database source mappings are not supported.')
                    schema = mapping.get('schema')
                    table = mapping.get('identifier') or mapping.get('table_name')
                    if any('{{' in str(value) for value in (schema, table)):
                        raise ValueError('Dynamic source mappings are not supported.')
                    aliases.update(alias for alias, physical in bindings.items()
                        if physical[1] == table and (not schema or physical[0] == schema))
                if len(aliases) != 1:
                    raise ValueError('Missing or ambiguous declared source mapping.')
                replacement = quote(aliases.pop())
            else:
                raise ValueError('Unsupported public input call: ' + name)
        pieces.append(replacement)
        position = match.end()
    pieces.append(text[position:])
    result = ''.join(pieces)
    if '{{' in result or '}}' in result:
        raise ValueError('Unresolved public template.')
    if variable_markers:
        from tableflow.extraction.core.logical_inputs import _query
        from sqlglot import exp
        try:
            tree, sources = _query(result)
        except ParseError as exc:
            raise ValueError('Variables are supported only as complete FROM/JOIN relation references.') from exc
        if not set(variable_markers).issubset(sources):
            raise ValueError('Variables are supported only as complete FROM/JOIN relation references.')
        ctes = {node.alias_or_name.casefold() for node in tree.find_all(exp.CTE)}
        for marker, relation in variable_markers.items():
            _, dependencies = _query('SELECT * FROM ' + relation)
            if len(dependencies) != 1 or set(dependencies).intersection(ctes):
                raise ValueError('Variable relation collides with a local CTE or is not one declared input.')
            result = result.replace(marker, relation)
    return result


def build_public_input_plan(proposal, bindings, context, *, maximum_definitions=32, requested_inputs=None):
    """Resolve explicit input names or a proposal, never execute a downstream draft."""
    from tableflow.extraction.core.logical_inputs import _query

    try:
        mappings = context.get('public_sources') or []
        variables = _root_variable_values(context)
        if requested_inputs is not None:
            if (proposal is not None or not isinstance(requested_inputs, list) or not 1 <= len(requested_inputs) <= 12
                    or any(not isinstance(name, str) or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,127}', name)
                           for name in requested_inputs)
                    or len({name.casefold() for name in requested_inputs}) != len(requested_inputs)):
                raise ValueError('Declare at most12 distinct input identities, without a competing SQL proposal.')
            roots = {name.casefold(): '' for name in requested_inputs}
        else:
            if not isinstance(proposal, str) or not proposal.strip():
                raise ValueError('Explicit relational input names or a SQL input plan are required.')
            _, roots = _query(compile_public_select(proposal, bindings, mappings, relation_variables=variables))
        if not roots:
            raise ValueError('No explicit relational input plan.')
        physical = {name.casefold(): name for name in bindings}
        index = {}
        for definition in context.get('definitions') or []:
            index.setdefault(definition['name'].casefold(), []).append(definition)
        compiled, visiting = {}, set()

        def visit(name):
            if name in physical or name in compiled:
                return
            if name in visiting or len(visiting) + len(compiled) >= maximum_definitions:
                raise ValueError('Cyclic or excessive public input graph.')
            if len(index.get(name, [])) != 1 or index[name][0].get('truncated'):
                raise ValueError('Missing, ambiguous or truncated public input definition: ' + name)
            original = index[name][0]
            root_definition = not original.get('path', '').replace('\\', '/').startswith('dbt_packages/')
            sql = compile_public_select(original['sql'], bindings, mappings,
                                        relation_variables=variables if root_definition else None)
            _, dependencies = _query(sql)
            visiting.add(name)
            for dependency in dependencies:
                visit(dependency)
            visiting.remove(name)
            compiled[name] = {**original, 'sql': sql}

        for name in roots:
            visit(name)
        return {'status': 'ready', 'reason': '', 'requested_inputs': [physical.get(name) or compiled[name]['name'] for name in roots],
                'definitions': list(compiled.values()),
                'scope': 'Caller-selected upstream inputs, not a trusted downstream SQL answer.'}
    except (ValueError, TypeError, KeyError, SyntaxError, ParseError) as exc:
        return {'status': 'unsupported', 'reason': str(exc)[:800], 'requested_inputs': [], 'definitions': []}
