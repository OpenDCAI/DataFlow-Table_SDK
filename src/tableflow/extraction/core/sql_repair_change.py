"""Conservative duplicate detection, not a proof of SQL equivalence."""

from __future__ import annotations

import sqlglot
from sqlglot import exp


def may_change_sql_result(previous_sql: str, candidate_sql: str) -> bool:
    """Allow a repair unless complete parsed statements are identical.

    Ordering, multiplicity, output names and every statement are part of the
    comparison. An AST difference is permission to try, not evidence of a
    correct repair. Uncertain parsing must not veto a potentially useful fix.
    """
    if previous_sql.strip() == candidate_sql.strip():
        return False

    def signature(sql: str) -> tuple[str, ...] | None:
        statements = sqlglot.parse(sql, read="postgres")
        if not statements or any(statement is None for statement in statements):
            return None
        if any(statement.find(exp.Command) is not None for statement in statements):
            return None
        return tuple(
            statement.sql(dialect="postgres", normalize=True, pretty=False, comments=False)
            for statement in statements
        )

    try:
        previous = signature(previous_sql)
        candidate = signature(candidate_sql)
    except Exception:
        return True
    return previous is None or candidate is None or previous != candidate
