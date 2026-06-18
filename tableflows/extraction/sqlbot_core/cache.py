from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Dict, Optional


@dataclass
class CachedSQL:
    sql: str
    source: str


_SQL_CACHE: Dict[str, CachedSQL] = {}


def _stable_hash(payload: dict) -> str:
    text = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def build_cache_key(*, question: str, schema_text: str, output_mode: str, data_format: str) -> str:
    return _stable_hash(
        {
            "question": question,
            "schema_text": schema_text,
            "output_mode": output_mode,
            "data_format": data_format,
        }
    )


def get_cached_sql(cache_key: str) -> Optional[CachedSQL]:
    return _SQL_CACHE.get(cache_key)


def put_cached_sql(cache_key: str, sql: str, source: str) -> None:
    if sql:
        _SQL_CACHE[cache_key] = CachedSQL(sql=sql, source=source)
