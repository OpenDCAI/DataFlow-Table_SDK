from __future__ import annotations

from typing import Any, Dict, List


FALLBACK_EXAMPLES: List[Dict[str, Any]] = [
    {
        "question": "Return all distinct cities sorted alphabetically.",
        "sql": 'SELECT DISTINCT "city" FROM "customers" ORDER BY "city" ASC',
        "description": "Distinct dimension values with explicit ordering.",
        "pattern": "distinct",
    },
    {
        "question": "Count the total number of rows.",
        "sql": 'SELECT COUNT(*) AS row_count FROM "customers"',
        "description": "Simple scalar aggregation.",
        "pattern": "count",
    },
    {
        "question": "Join customers and orders and sort by amount descending.",
        "sql": (
            'SELECT t1."name" AS "customers_name", t1."city" AS "customers_city", '
            't2."amount" AS "orders_amount" '
            'FROM "customers" t1 JOIN "orders" t2 ON t1."id" = t2."customer_id" '
            'ORDER BY t2."amount" DESC'
        ),
        "description": "Two-table join with explicit aliases and sorting.",
        "pattern": "join",
    },
]

