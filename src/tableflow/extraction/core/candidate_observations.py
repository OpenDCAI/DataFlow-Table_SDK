"""Bounded observations from an existing local candidate, without answer labels.

Queries read schemas and counts only. They never execute a candidate SQL string,
infer expected counts, repair data, or certify business meaning.
"""

import hashlib
from pathlib import PurePosixPath
import threading

import duckdb
import sqlglot
from sqlglot import exp
from sqlglot.optimizer.scope import traverse_scope


def sql_source_relations(sql):
    trees = sqlglot.parse(sql, read='duckdb')
    if len(trees) != 1 or not isinstance(trees[0], exp.Query):
        raise ValueError('Observe one SQL query only.')
    relations = set()
    warnings = []
    for scope in traverse_scope(trees[0]):
        for _, (_, source) in scope.selected_sources.items():
            if not isinstance(source, exp.Table):
                continue
            if not isinstance(source.this, exp.Identifier):
                warnings.append('Dynamic input is not introspected.')
                continue
            relations.add((source.catalog or '', source.db or '', source.name))
    return sorted(relations), sorted(set(warnings))


def observe_candidate_database(database, artifacts, *, required_by_model=None, maximum_relations=8,
                               count_timeout_seconds=2, maximum_characters=14000):
    if not 1 <= maximum_relations <= 16 or not 0 < count_timeout_seconds <= 5:
        raise ValueError('Explicit small observation budgets are required.')
    if not isinstance(artifacts, dict) or maximum_characters < 100:
        raise ValueError('Invalid artifact/evidence boundary.')
    required_by_model = required_by_model or {}
    parsed = []
    for name, sql in sorted(artifacts.items()):
        path = PurePosixPath(name.replace('\\', '/'))
        if path.suffix.lower() != '.sql':
            continue
        if path.is_absolute() or '..' in path.parts or ':' in str(path):
            raise ValueError('Unsafe model path.')
        try:
            refs, warnings = sql_source_relations(sql)
            parsed.append({'model_path': path.as_posix(), 'model_name': path.stem,
                'sql_sha256': hashlib.sha256(sql.encode()).hexdigest(), 'references': refs, 'warnings': warnings})
        except (ValueError, sqlglot.errors.SqlglotError) as exc:
            parsed.append({'model_path': path.as_posix(), 'status': 'sql_not_resolved',
                           'error_type': type(exc).__name__})
    profiles = {}
    with duckdb.connect(str(database), read_only=True, config={
            'threads': '1', 'enable_external_access': 'false', 'memory_limit': '256MB'}) as db:
        rows = db.execute('SELECT table_catalog, table_schema, table_name, column_name, data_type '
                          'FROM information_schema.columns ORDER BY ordinal_position').fetchall()
        for catalog, schema, table, column, dtype in rows:
            profiles.setdefault((catalog, schema, table), []).append({'name': column, 'type': dtype})
        current = db.execute('SELECT current_database()').fetchone()[0]
        selected, models = {}, []

        def resolve(catalog, schema, table):
            matches = [key for key in profiles if key[0].casefold() == (catalog or current).casefold()
                       and (not schema or key[1].casefold() == schema.casefold())
                       and key[2].casefold() == table.casefold()]
            return matches[0] if len(matches) == 1 else None

        def profile(key):
            if key is None:
                return {'status': 'missing_or_ambiguous_relation'}
            if key in selected:
                return selected[key]
            if len(selected) >= maximum_relations:
                return {'status': 'relation_budget_exhausted'}
            quote = lambda text: '"' + text.replace('"', '""') + '"'
            observed = {'status': 'observed', 'schema': key[1], 'table': key[2], 'columns': profiles[key]}
            timer = threading.Timer(count_timeout_seconds, db.interrupt)
            timer.daemon = True
            timer.start()
            try:
                observed['observed_rows'] = db.execute('SELECT COUNT(*) FROM ' + quote(key[1]) + '.' + quote(key[2])).fetchone()[0]
            except duckdb.Error as exc:
                observed['count_status'] = 'unavailable'
                observed['count_error_type'] = type(exc).__name__
            finally:
                timer.cancel()
                timer.join()
            selected[key] = observed
            return observed

        for item in parsed:
            if item.get('status'):
                models.append(item)
                continue
            # Output identity is observed only if an exact basename is unique.
            # Aliased/absent outputs stay unknown, never a guessed hard failure.
            output = profile(resolve('', '', item['model_name']))
            required = required_by_model.get(item['model_path']) or []
            if not isinstance(required, (list, tuple)) or any(not isinstance(name, str) for name in required):
                raise ValueError('Explicit output names must be strings.')
            missing = (sorted({name.casefold() for name in required}
                             - {column['name'].casefold() for column in output['columns']})
                       if output.get('status') == 'observed' else None)
            models.append({'model_path': item['model_path'], 'sql_sha256': item['sql_sha256'],
                'output_relation': output, 'required_output_names': required,
                'missing_explicit_output_names': missing,
                'input_relations': [{'requested_schema': schema, 'requested_table': table,
                                    'observation': profile(resolve(catalog, schema, table))}
                                   for catalog, schema, table in item['references']],
                'warnings': item['warnings']})
    result = {'status': 'observed', 'models': models, 'relations_observed': len(selected),
        'model_calls': 0, 'score_labels_used': False,
        'scope': 'Final saved database observations, not invocation-time inputs or expected answers. '
                 'Schema/counts and passing output checks are NOT proof of business correctness. '
                 'Unobserved or aliased outputs are unknown, not evidence of non-delivery.'}
    import json
    length = len(json.dumps(result, ensure_ascii=False))
    if length > maximum_characters:
        return {'status': 'over_budget', 'required_characters': length,
                'maximum_characters': maximum_characters, 'model_calls': 0,
                'scope': 'Complete observations omitted, not silently clipped or treated as validation.'}
    return result
