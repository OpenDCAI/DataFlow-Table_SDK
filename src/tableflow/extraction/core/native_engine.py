"""
Native extraction engine implemented inside this repository.

Current scope:
- single/multi-datasource execution
- CSV and SQLite datasources
- heuristic SQL planning for common retrieval tasks
- direct SQL passthrough when the question itself is a SQL statement
"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Sequence, Tuple

import duckdb
import pandas as pd

from tableflow.core.data_loader import load_table as _shared_load_table
from tableflow.extraction.config import IMAGE_EXTS

_IMAGE_EXTS = set(IMAGE_EXTS)


def _is_image_spec(spec: Dict[str, Any]) -> bool:
    """Return True when a datasource spec refers to an image file.

    Image datasources are not SQL-queryable and are skipped by the native
    engine; they are handled by the vision tools instead.
    """
    if str(spec.get("type", "")).lower() == "image":
        return True
    connection_config = spec.get("connection_config") or {}
    file_path = str(connection_config.get("file_path") or "")
    return bool(file_path) and Path(file_path).suffix.lower() in _IMAGE_EXTS


def _normalize_name(text: str) -> str:
    return "".join(ch for ch in (text or "").lower() if ch.isalnum())


def _table_name_from_spec(spec: Dict[str, Any]) -> str:
    connection_config = spec.get("connection_config", {}) or {}
    if connection_config.get("table_name"):
        return str(connection_config["table_name"])
    file_path = connection_config.get("file_path", "")
    db_path = connection_config.get("database_path", "")
    return Path(file_path or db_path or spec.get("name", "data")).stem or str(spec.get("name", "data"))


def datasource_type(spec: Dict[str, Any]) -> str:
    return str(spec.get("type", "")).lower()


def sql_dialect_for_datasources(
    datasource_specs: Sequence[Dict[str, Any]],
) -> str:
    """Return the actual SQL dialect for a homogeneous datasource set."""

    source_types = {
        datasource_type(spec)
        for spec in datasource_specs
        if not _is_image_spec(spec)
    }
    # Local tabular sources execute through DuckDB. PostgreSQL sources execute
    # remotely and need PostgreSQL syntax in generation and repair prompts.
    return "postgres" if source_types == {"postgres"} else "duckdb"


def _csv_schema(spec: Dict[str, Any]) -> Tuple[str, pd.DataFrame]:
    connection_config = spec.get("connection_config", {}) or {}
    file_path = connection_config.get("file_path")
    if not file_path:
        raise ValueError("CSV datasource requires connection_config.file_path")
    table_name = _table_name_from_spec(spec)
    df = _shared_load_table(file_path)
    if df is None:
        raise ValueError(f"Could not load CSV datasource: {file_path}")
    return table_name, df


def _parquet_schema(spec: Dict[str, Any]) -> Tuple[str, pd.DataFrame]:
    connection_config = spec.get("connection_config", {}) or {}
    file_path = connection_config.get("file_path")
    if not file_path:
        raise ValueError("Parquet datasource requires connection_config.file_path")
    table_name = _table_name_from_spec(spec)
    df = _shared_load_table(file_path)
    if df is None:
        raise ValueError(f"Could not load Parquet datasource: {file_path}")
    return table_name, df


def _sqlite_schema(spec: Dict[str, Any]) -> Tuple[str, List[str]]:
    connection_config = spec.get("connection_config", {}) or {}
    db_path = connection_config.get("database_path")
    if not db_path:
        raise ValueError("SQLite datasource requires connection_config.database_path")

    explicit_table = connection_config.get("table_name")
    with sqlite3.connect(db_path) as conn:
        if explicit_table:
            table_name = str(explicit_table)
        else:
            cursor = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name LIMIT 1"
            )
            row = cursor.fetchone()
            if not row:
                raise ValueError("SQLite datasource contains no user tables.")
            table_name = str(row[0])

        cursor = conn.execute(f'PRAGMA table_info("{table_name}")')
        columns = [str(item[1]) for item in cursor.fetchall()]

    return table_name, columns


def _postgres_connection_config(spec: Dict[str, Any]) -> Dict[str, Any]:
    """Return the connection settings for a PostgreSQL datasource.

    Importing the driver stays lazy so CSV/SQLite-only installations do not
    acquire a PostgreSQL dependency.  Hosts provide credentials through the
    datasource configuration or their own environment-resolution layer.
    """

    config = dict(spec.get("connection_config", {}) or {})
    required = ("host", "database", "user")
    missing = [name for name in required if not config.get(name)]
    if missing:
        raise ValueError(
            "PostgreSQL datasource requires connection_config."
            + ", ".join(missing)
        )
    return config


def _quoted_identifier(identifier: str) -> str:
    return '"' + str(identifier).replace('"', '""') + '"'


def _postgres_connect(config: Dict[str, Any]):
    try:
        import psycopg2
    except ImportError as exc:  # pragma: no cover - optional dependency
        raise RuntimeError(
            "PostgreSQL datasources require the optional 'postgres' "
            "dependency (install psycopg2-binary)."
        ) from exc
    kwargs = {
        key: config[key]
        for key in ("host", "port", "database", "user", "password", "sslmode")
        if config.get(key) not in (None, "")
    }
    return psycopg2.connect(**kwargs)


def _postgres_query_dataframe(
    config: Dict[str, Any],
    sql: str,
    params: Sequence[Any] | None = None,
) -> pd.DataFrame:
    """Execute through the native driver without pandas DBAPI warnings."""

    with _postgres_connect(config) as connection:
        with connection.cursor() as cursor:
            cursor.execute(sql, tuple(params or ()))
            if cursor.description is None:
                return pd.DataFrame()
            columns = [str(column.name) for column in cursor.description]
            return pd.DataFrame(cursor.fetchall(), columns=columns)


def _postgres_schema(spec: Dict[str, Any]) -> Tuple[str, pd.DataFrame]:
    config = _postgres_connection_config(spec)
    table_name = str(config.get("table_name") or spec.get("name") or "")
    if not table_name:
        raise ValueError("PostgreSQL datasource requires connection_config.table_name")
    schema = str(config.get("schema") or "public")
    limit = max(1, int(config.get("profile_row_limit") or 2000))
    query = (
        f"SELECT * FROM {_quoted_identifier(schema)}.{_quoted_identifier(table_name)} "
        "LIMIT %s"
    )
    return table_name, _postgres_query_dataframe(config, query, (limit,))


def _postgres_execution_config(
    datasource_specs: Sequence[Dict[str, Any]],
) -> Dict[str, Any] | None:
    """Return a shared PostgreSQL connection only for a homogeneous source set."""

    postgres_specs = [
        spec for spec in datasource_specs if not _is_image_spec(spec)
        and datasource_type(spec) == "postgres"
    ]
    if not postgres_specs or len(postgres_specs) != len(
        [spec for spec in datasource_specs if not _is_image_spec(spec)]
    ):
        return None
    first = _postgres_connection_config(postgres_specs[0])
    identity_keys = ("host", "port", "database", "user", "password", "sslmode")
    for spec in postgres_specs[1:]:
        candidate = _postgres_connection_config(spec)
        if any(candidate.get(key) != first.get(key) for key in identity_keys):
            raise ValueError(
                "A native SQL request cannot mix PostgreSQL connections."
            )
    return first


def _load_table_dataframe(spec: Dict[str, Any]) -> Tuple[str, pd.DataFrame]:
    ds_type = datasource_type(spec)
    if ds_type == "csv":
        return _csv_schema(spec)

    if ds_type == "parquet":
        return _parquet_schema(spec)

    if ds_type == "sqlite":
        connection_config = spec.get("connection_config", {}) or {}
        db_path = connection_config.get("database_path")
        if not db_path:
            raise ValueError("SQLite datasource requires connection_config.database_path")
        table_name, _ = _sqlite_schema(spec)
        with sqlite3.connect(db_path) as conn:
            df = pd.read_sql_query(f'SELECT * FROM "{table_name}"', conn)
        return table_name, df

    if ds_type == "postgres":
        return _postgres_schema(spec)

    raise ValueError(f"Native extraction does not yet support datasource type: {ds_type}")


def load_native_tables(datasource_specs: Sequence[Dict[str, Any]]) -> Dict[str, pd.DataFrame]:
    table_frames: Dict[str, pd.DataFrame] = {}
    for spec in datasource_specs:
        if _is_image_spec(spec):
            # Image datasources are handled by the vision tools, not the SQL engine.
            continue
        table_name, df = _load_table_dataframe(spec)
        table_frames[table_name] = df
    return table_frames


def infer_native_join_hints(datasource_specs: Sequence[Dict[str, Any]]) -> List[str]:
    table_frames = load_native_tables(datasource_specs)
    table_names = list(table_frames.keys())
    hints: List[str] = []

    for hint in _value_overlap_join_hints(table_frames):
        if hint not in hints:
            hints.append(hint)

    for i in range(len(table_names)):
        for j in range(i + 1, len(table_names)):
            left_name = table_names[i]
            right_name = table_names[j]
            join_key = _common_join_key(
                left_name,
                list(table_frames[left_name].columns),
                right_name,
                list(table_frames[right_name].columns),
            )
            if join_key:
                left_key, right_key = join_key
                hint = f'{left_name}."{left_key}" = {right_name}."{right_key}"'
                if hint not in hints:
                    hints.append(hint)

    return hints


def _is_key_like_column(column: str) -> bool:
    normalized = _normalize_name(column)
    if normalized in {"id", "key"}:
        return True
    if re.match(r"^k\d+$", normalized):
        return True
    return "id" in normalized or "key" in normalized


def _normalize_join_value(value: Any) -> str | None:
    if pd.isna(value):
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        numeric = float(text.replace(",", ""))
    except ValueError:
        return text.lower()
    if numeric.is_integer():
        return str(int(numeric))
    return str(numeric)


def _join_value_set(series: pd.Series, max_values: int = 2000) -> set[str]:
    values: set[str] = set()
    for value in series.dropna().head(max_values).tolist():
        normalized = _normalize_join_value(value)
        if normalized is not None:
            values.add(normalized)
    return values


def _value_overlap_join_hints(table_frames: Dict[str, pd.DataFrame]) -> List[str]:
    candidates: List[Tuple[float, str]] = []
    table_names = list(table_frames.keys())
    value_cache: Dict[Tuple[str, str], set[str]] = {}

    for i in range(len(table_names)):
        for j in range(i + 1, len(table_names)):
            left_name = table_names[i]
            right_name = table_names[j]
            left_df = table_frames[left_name]
            right_df = table_frames[right_name]
            for left_col in left_df.columns:
                if not _is_key_like_column(str(left_col)):
                    continue
                left_values = value_cache.setdefault((left_name, str(left_col)), _join_value_set(left_df[left_col]))
                if len(left_values) < 2:
                    continue
                for right_col in right_df.columns:
                    if not _is_key_like_column(str(right_col)):
                        continue
                    right_values = value_cache.setdefault((right_name, str(right_col)), _join_value_set(right_df[right_col]))
                    if len(right_values) < 2:
                        continue
                    overlap = left_values & right_values
                    if len(overlap) < 2:
                        continue
                    overlap_ratio = len(overlap) / max(min(len(left_values), len(right_values)), 1)
                    if overlap_ratio < 0.6:
                        continue
                    score = overlap_ratio + min(len(overlap), 25) / 100.0
                    if _normalize_name(str(left_col)) == _normalize_name(str(right_col)):
                        score += 0.05
                    hint = f'{left_name}."{left_col}" = {right_name}."{right_col}"'
                    candidates.append((score, hint))

    candidates.sort(key=lambda item: item[0], reverse=True)
    hints: List[str] = []
    for _, hint in candidates:
        if hint not in hints:
            hints.append(hint)
        if len(hints) >= 12:
            break
    return hints


def build_native_schema_text(datasource_specs: Sequence[Dict[str, Any]], sample_rows: int = 3) -> str:
    table_frames = load_native_tables(datasource_specs)
    parts: List[str] = []
    for table_name, df in table_frames.items():
        parts.append(f"Table: {table_name}")
        parts.append(f"Rows: {len(df)}")
        parts.append("Columns:")
        for column in df.columns:
            sample_values = df[column].dropna().astype(str).head(sample_rows).tolist()
            dtype = str(df[column].dtype)
            sample_text = ", ".join(sample_values) if sample_values else "n/a"
            parts.append(f'- "{column}" ({dtype}) sample: {sample_text}')
        parts.append("")
    return "\n".join(parts).strip()


def _table_roots(table_name: str) -> List[str]:
    normalized = _normalize_name(table_name)
    roots = [normalized]
    if normalized.endswith("s") and len(normalized) > 1:
        roots.append(normalized[:-1])
    return list(dict.fromkeys([root for root in roots if root]))


def _common_join_key(
    left_name: str,
    left_cols: Sequence[str],
    right_name: str,
    right_cols: Sequence[str],
) -> Tuple[str, str] | None:
    left_norm = {_normalize_name(col): col for col in left_cols}
    right_norm = {_normalize_name(col): col for col in right_cols}

    left_roots = _table_roots(left_name)
    right_roots = _table_roots(right_name)

    if "id" in left_norm:
        for root in left_roots:
            candidate = f"{root}id"
            if candidate in right_norm:
                return left_norm["id"], right_norm[candidate]

    if "id" in right_norm:
        for root in right_roots:
            candidate = f"{root}id"
            if candidate in left_norm:
                return left_norm[candidate], right_norm["id"]

    for key in left_norm.keys() & right_norm.keys():
        return left_norm[key], right_norm[key]

    if "id" in left_norm:
        left_id = left_norm["id"]
        primary_like_right = {f"{root}id" for root in right_roots}
        for right_key, right_col in right_norm.items():
            if right_key.endswith("id") and right_key not in primary_like_right:
                return left_id, right_col

    if "id" in right_norm:
        right_id = right_norm["id"]
        primary_like_left = {f"{root}id" for root in left_roots}
        for left_key, left_col in left_norm.items():
            if left_key.endswith("id") and left_key not in primary_like_left:
                return left_col, right_id

    return None


def _execute_duckdb_query(table_frames: Dict[str, pd.DataFrame], sql: str) -> pd.DataFrame:
    conn = duckdb.connect(":memory:")
    try:
        for table_name, df in table_frames.items():
            conn.register(table_name, df)
        return conn.execute(sql).df()
    finally:
        conn.close()


def execute_native_sql(datasource_specs: Sequence[Dict[str, Any]], sql: str) -> pd.DataFrame:
    postgres_config = _postgres_execution_config(datasource_specs)
    if postgres_config is not None:
        return _postgres_query_dataframe(postgres_config, str(sql or ""))
    table_frames = load_native_tables(datasource_specs)
    return _execute_duckdb_query(table_frames, sql)
