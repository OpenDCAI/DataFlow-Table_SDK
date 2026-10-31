"""Opt-in static calculation evidence; no execution, LLM, or semantic rewrite."""

import hashlib
import json
import re

import sqlglot
from sqlglot import exp
from sqlglot.lineage import lineage

from tableflow.extraction.core.output_contract import declared_projection_columns


_RELATION = re.compile(r'''\{\{\s*(ref|source)\s*\(\s*(['"])([^'"]+)\2\s*(?:,\s*(['"])([^'"]+)\4\s*)?\)\s*\}\}''')


def fingerprints(definition):
    text = definition['sql']
    normalized = hashlib.sha256(text.encode('utf-8')).hexdigest()
    accepted = {normalized}
    # read_text performs universal-newline decoding. Accept only its known
    # uniform CRLF counterpart, never an unrelated advertised file checksum.
    if '\r' not in text:
        accepted.add(hashlib.sha256(text.replace('\n', '\r\n').encode('utf-8')).hexdigest())
    advertised = definition.get('source_sha256', normalized)
    if advertised not in accepted:
        raise ValueError('Source digest mismatch.')
    return {'source_sha256': advertised, 'sql_text_sha256': normalized}


def static_sql(sql):
    def substitute(match):
        kind, _, first, _, second = match.groups()
        if (kind == 'ref' and second is not None) or (kind == 'source' and second is None):
            raise ValueError('Unsupported relation placeholder.')
        names = [first] if kind == 'ref' else [first, second]
        return '.'.join('"' + name.replace('"', '""') + '"' for name in names)
    literal = _RELATION.sub(substitute, sql)
    if any(marker in literal for marker in ('{{', '{%', '{#')):
        raise ValueError('Unknown template; no partial evidence.')
    return literal


def _scope_context(source):
    if not isinstance(source, exp.Select):
        return {}
    result = {}
    for key in ('from_', 'where', 'group', 'having', 'qualify', 'distinct', 'order', 'limit'):
        clause = source.args.get(key)
        if clause is not None:
            result[key] = clause.sql(dialect='duckdb')
    if source.args.get('joins'):
        result['joins'] = [join.sql(dialect='duckdb') for join in source.args['joins']]
    return result


def metric_slices(definition, required_columns, *, input_definitions=(),
                  maximum_characters=3500, maximum_fields=64):
    """Explain supplied field provenance without treating names as equivalence.

    Every included field keeps its entire lineage slice and each intermediate
    scope's filters/joins/group/order/limit. If it cannot fit, omit the field,
    never truncate an expression or remove its population restrictions.
    """
    if maximum_characters < 2 or not 0 <= maximum_fields <= 64:
        raise ValueError('Invalid static evidence budget.')
    result = {'fields': [], 'scopes': {}, 'omitted_fields': [], 'model_calls': 0,
        'scope': 'Related supplied SQL evidence, not proof of semantic equivalence. '
                 'Check requested entity, metric and population before adapting.',
        'maximum_characters': maximum_characters, 'encoded_characters': 0}
    sql = definition.get('sql')
    if not isinstance(sql, str) or len(sql) > 100000 or not sql.strip():
        return {**result, 'reason': 'invalid_or_oversized_source'}
    try:
        digest = fingerprints(definition)
    except ValueError:
        return {**result, 'reason': 'source_digest_mismatch'}
    names = declared_projection_columns(sql)
    if not names or len(names) > 64:
        return {**result, 'reason': 'unresolved_or_oversized_public_projection'}
    requested = list(dict.fromkeys(required_columns))
    if any(not isinstance(name, str) for name in requested):
        raise ValueError('Requested field names must be strings.')
    if len({name.casefold() for name in requested}) != len(requested):
        return {**result, 'reason': 'ambiguous_requested_fields'}
    available = {name.casefold(): name for name in names}
    targets = [available[name.casefold()] for name in requested if name.casefold() in available]
    if len(input_definitions) > 128:
        return {**result, 'reason': 'input_definition_budget'}
    schema, interfaces = {}, []
    counts = {}
    for item in input_definitions:
        counts[item.get('name')] = counts.get(item.get('name'), 0) + 1
    try:
        literal = static_sql(sql)
        tables = {table.name for table in sqlglot.parse_one(literal, read='duckdb').find_all(exp.Table)}
        for item in input_definitions:
            name, body = item.get('name'), item.get('sql')
            if name not in tables or counts[name] != 1 or not isinstance(body, str):
                continue
            columns = declared_projection_columns(body)
            try:
                fingerprint = fingerprints(item)
            except ValueError:
                continue
            if not columns:
                continue
            schema[name] = {column: 'UNKNOWN' for column in columns}
            interfaces.append({'name': name, **fingerprint,
                               **({'path': item['path']} if 'path' in item else {})})
        nodes = lineage(None, literal, schema=schema, dialect='duckdb')
    except (ValueError, sqlglot.errors.SqlglotError):
        return {**result, 'reason': 'unresolved_static_lineage'}
    if not isinstance(nodes, dict):
        return {**result, 'reason': 'unresolved_static_lineage'}
    provenance = {key: definition[key] for key in ('name', 'path') if key in definition}
    provenance.update(digest)
    if interfaces:
        provenance['input_interfaces'] = interfaces
    result['source'] = provenance
    for name in targets:
        if len(result['fields']) >= maximum_fields:
            result['omitted_fields'].append({'name': name, 'reason': 'field_budget'})
            continue
        node = nodes.get(name)
        if node is None:
            result['omitted_fields'].append({'name': name, 'reason': 'unresolved_lineage'})
            continue
        steps, scopes, unresolved = [], dict(result['scopes']), False
        for current in node.walk():
            if isinstance(current.expression, (exp.Placeholder, exp.Star)) or (
                    isinstance(current.expression, exp.Select) and any(
                        isinstance(selected, exp.Star) for selected in current.expression.selects)):
                unresolved = True
                break
            scope = _scope_context(current.source)
            scope_id = hashlib.sha256(json.dumps(scope, sort_keys=True).encode()).hexdigest()[:16]
            if scope:
                scopes[scope_id] = scope
            steps.append({'name': current.name, 'expression': current.expression.sql(dialect='duckdb'),
                          **({'scope': scope_id} if scope else {})})
        if unresolved:
            result['omitted_fields'].append({'name': name, 'reason': 'unresolved_physical_source'})
            continue
        field = {'name': name, 'steps': steps}
        packet = {'source': provenance, 'fields': result['fields'] + [field], 'scopes': scopes}
        encoded = len(json.dumps(packet, ensure_ascii=False, separators=(',', ':')))
        if encoded > maximum_characters:
            result['omitted_fields'].append({'name': name, 'reason': 'character_budget'})
            continue
        result['fields'].append(field)
        result['scopes'] = scopes
        result['encoded_characters'] = encoded
    result['reason'] = 'selected' if result['fields'] else 'no_complete_slice_fits'
    return result
