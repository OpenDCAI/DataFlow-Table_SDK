"""Bounded same-entity projection proposals; a model still decides their meaning."""

import sqlglot
from sqlglot import exp
from sqlglot.optimizer.scope import build_scope

from .column_alignment import OPAQUE_COLUMN, _number
from .evidence_quality import name_tokens


def property_binding_candidate(sql: str, schema: dict, frames: dict) -> dict:
    if schema.get('semantic_context') or schema.get('sql_dialect', 'duckdb') != 'duckdb':
        return {}
    try:
        tree = sqlglot.parse_one(sql, read='duckdb')
    except sqlglot.errors.ParseError:
        return {}
    if not isinstance(tree, exp.Select) or any(tree.args.get(key) for key in (
            'with_', 'group', 'having', 'qualify', 'distinct', 'limit', 'offset')):
        return {}
    if tree.find(exp.AggFunc) or tree.find(exp.Window):
        return {}
    if any(not isinstance(item.unalias(), exp.Column) or isinstance(item.unalias().this, exp.Star)
           for item in tree.expressions):
        return {}
    scope = build_scope(tree)
    if scope is None:
        return {}
    sources = {alias: node.name for alias, node in scope.sources.items() if isinstance(node, exp.Table)}
    tables = {table['name']: table for table in schema.get('tables') or []}

    def resolve(column):
        options = [column.table] if column.table else [alias for alias, table in sources.items()
            if table in frames and column.name in frames[table].columns]
        return options[0] if len(options) == 1 and options[0] in sources else None

    projected = {}
    for projection in tree.expressions:
        column = projection.unalias()
        if isinstance(column, exp.Column) and (alias := resolve(column)):
            projected.setdefault(alias, set()).add(column.name)

    def text_values(values, minimum=3):
        values = values.dropna().astype(str)
        return values if len(values) >= minimum and all(_number(value) is None for value in values) else None

    candidates = []
    for index, projection in enumerate(tree.expressions):
        if not name_tokens(projection.alias_or_name) & {'detail', 'description', 'address'}:
            continue
        column = projection.unalias()
        if not isinstance(column, exp.Column) or not (alias := resolve(column)):
            continue
        if (not OPAQUE_COLUMN.fullmatch(column.name)
                and not name_tokens(column.name) & {'id', 'key', 'identifier'}):
            continue
        table = sources[alias]
        if table not in frames or table not in tables:
            continue
        frame = frames[table]
        if len(frame) != tables[table].get('rows') or not 3 <= len(frame) <= 128:
            continue
        current = frame[column.name].dropna().astype(str)
        if len(current) < 3 or not all(_number(value) is not None for value in current):
            continue
        # Two independently selected text properties establish the entity context,
        # not the meaning of the remaining attribute. The model must judge that.
        context = [key for key in projected[alias] if key != column.name and text_values(frame[key]) is not None]
        if len(context) < 2:
            continue
        remaining = [str(key) for key in frame.columns if key not in projected[alias]
                     and text_values(frame[key], minimum=1) is not None]
        if len(remaining) != 1:
            continue
        output = projection.alias_or_name
        if any(node.name == output and not node.table for key in ('where', 'order')
               if tree.args.get(key) for node in tree.args[key].find_all(exp.Column)):
            continue
        replacement = exp.column(remaining[0], table=alias, quoted=True)
        rewritten = tree.copy()
        rewritten.expressions[index].replace(exp.alias_(replacement, output, quoted=True))
        candidates.append({'sql': rewritten.sql(dialect='duckdb'), 'output_alias': output,
            'source_table': table, 'original_column': column.name, 'candidate_column': remaining[0],
            'current_values': [value[:120] for value in current.drop_duplicates().head(3)],
            'candidate_values': [value[:120] for value in frame[remaining[0]].dropna().astype(str).drop_duplicates().head(3)],
            'candidate_non_null_rows': int(frame[remaining[0]].notna().sum()), 'entity_rows': len(frame),
            'other_selected_properties': sorted({item.alias_or_name for item in tree.expressions
                if isinstance(item.unalias(), exp.Column) and resolve(item.unalias()) == alias
                and item.unalias().name in context}),
            'unchanged_outputs': [item.alias_or_name for position, item in enumerate(tree.expressions) if position != index],
            'scope': 'Exactly one unused same-entity text attribute is available. This is a hypothesis '
                     'for a bounded model decision, not proof of the requested field semantics.'})
    return candidates[0] if len(candidates) == 1 else {}
