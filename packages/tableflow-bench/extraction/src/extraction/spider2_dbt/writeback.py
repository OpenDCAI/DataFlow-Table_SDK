"""Bind provided view definitions without creating recursive DBT writebacks."""

import duckdb

from tableflow.extraction.core.view_writeback import protect_view_writeback


def protect_model_writeback(workspace, path, sql, contract):
    root, path = workspace.resolve(), path.resolve()
    if not path.is_relative_to(root):
        raise ValueError('Model writeback must stay in the isolated project.')
    databases = list(root.glob('*.duckdb'))
    if len(databases) != 1 or not databases[0].resolve().is_relative_to(root):
        raise ValueError('One owned local database is required for writeback binding.')
    names = {path.stem}
    config = contract.get('config') or {}
    if isinstance(config, dict):
        alias = config.get('alias')
        if isinstance(alias, str) and alias and not any(marker in alias for marker in ('{{', '{%', '{#')):
            names.add(alias)
    with duckdb.connect(str(databases[0]), read_only=True, config={'threads': 1, 'enable_external_access': False}) as db:
        catalog = db.execute('select current_database()').fetchone()[0]
        views = [{'schema': schema, 'name': name, 'sql': text} for schema, name, text in db.execute(
            'select schema_name,view_name,sql from duckdb_views() where not internal and database_name=current_database()').fetchall()]
        if not any(row['name'].casefold() in {name.casefold() for name in names} for row in views):
            return {'status': 'unchanged', 'sql': sql, 'model_calls': 0}
        relations = db.execute('select table_schema,table_name from information_schema.tables '
                               'where table_catalog=current_database()').fetchall()
        builtins = [row[0] for row in db.execute("select function_name from duckdb_functions() "
            "group by function_name having bool_and(internal) and "
            "bool_and(function_type in ('scalar','aggregate')) and "
            "bool_and(not coalesce(has_side_effects,true)) and "
            "bool_and(stability in ('CONSISTENT','CONSISTENT_WITHIN_QUERY'))").fetchall()]
    return protect_view_writeback(sql, views=views, relations=relations, target_names=names, catalog=catalog,
                                  verified_builtins=builtins)
