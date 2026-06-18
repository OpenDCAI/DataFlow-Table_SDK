from __future__ import annotations

from typing import Any


def profile_sql_stub(connection_uri: str) -> dict[str, Any]:
    return {
        "artifact_type": "sql",
        "connection_uri": connection_uri,
        "implemented": False,
        "reason": "P0/P1 contract_centered prototype keeps SQL as an interface stub only.",
    }

