"""Opt-in diagnostic fixes for scorer transport/syntax defects, not SQL answers."""

from functools import wraps

from sqlglot.dialects import Dialect
from sqlglot.tokens import TokenType


def remove_plain_distinct(sqls):
    """Keep PostgreSQL operators; retain the existing plain-DISTINCT policy."""
    result = []
    for sql in sqls:
        try:
            tokens = Dialect.get_or_raise('postgres').tokenize(sql)
        except Exception:
            result.append(sql)
            continue
        spans = []
        for index, token in enumerate(tokens):
            if token.token_type != TokenType.DISTINCT:
                continue
            following = tokens[index + 1].token_type if index + 1 < len(tokens) else None
            previous = tokens[index - 1].token_type if index else None
            before_previous = tokens[index - 2].token_type if index > 1 else None
            if following == TokenType.ON:
                continue
            if following == TokenType.FROM and (previous == TokenType.IS or
                    (previous == TokenType.NOT and before_previous == TokenType.IS)):
                continue
            spans.append((token.start, token.end + 1))
        for start, end in reversed(spans):
            sql = sql[:start] + sql[end:]
        result.append(sql)
    return result


def install(db, utils, on_rebind=None):
    """Install only inside an isolated diagnostic child; never auto-deploy."""
    original_query = utils.perform_query

    @wraps(original_query)
    def query(sql, db_name, conn=None):
        if conn is not None:
            actual = conn.info.dbname
            if actual != db_name and on_rebind is not None:
                on_rebind({'requested_database': db_name, 'connection_database': actual})
            db_name = actual
        return original_query(sql, db_name, conn=conn)

    utils.perform_query = query
    utils.remove_distinct = db.remove_distinct = remove_plain_distinct
    return {'revision': 'diagnostic_scorer_compat_r1', 'reference_sql_changed': False,
            'empty_result_policy_changed': False, 'custom_tests_changed': False,
            'fixes': ['preserve_distinct_on_and_is_distinct_from', 'use_the_database_of_the_provided_connection']}
