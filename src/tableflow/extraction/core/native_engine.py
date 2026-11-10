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
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Dict, List, Sequence, Tuple

import duckdb
import pandas as pd
import sqlglot
from sqlglot import exp
from sqlglot.optimizer.scope import traverse_scope

from tableflow.core.data_loader import load_table as _shared_load_table
from tableflow.extraction.config import IMAGE_EXTS
from tableflow.extraction.core.sampling import representative_values
from tableflow.extraction.core.evidence_quality import join_name_prior
from tableflow.extraction.core.execution_budget import execute_dataframe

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
            join_keys = _named_join_keys(
                left_name,
                list(table_frames[left_name].columns),
                right_name,
                list(table_frames[right_name].columns),
            )
            # An equality-only hint cannot express ambiguity; defer multiple
            # alternatives to the measured relationship evidence instead.
            for left_key, right_key in join_keys if len(join_keys) == 1 else []:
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
    candidates: List[Tuple[float, int, str]] = []
    table_names = list(table_frames.keys())
    value_cache: Dict[Tuple[str, str], Tuple[set[str], bool]] = {}
    role_specs: Dict[str, tuple] = {}

    def values_for(table: str, frame: pd.DataFrame, column: Any) -> Tuple[set[str], bool]:
        key = (table, str(column))
        if key not in value_cache:
            sample = frame[column].iloc[:2000].dropna()
            value_cache[key] = (_join_value_set(sample), sample.is_unique)
        return value_cache[key]

    for i in range(len(table_names)):
        for j in range(i + 1, len(table_names)):
            left_name = table_names[i]
            right_name = table_names[j]
            left_df = table_frames[left_name]
            right_df = table_frames[right_name]
            for left_col in left_df.columns:
                if not _is_key_like_column(str(left_col)):
                    continue
                left_values, left_unique = values_for(left_name, left_df, left_col)
                if len(left_values) < 2:
                    continue
                for right_col in right_df.columns:
                    if not _is_key_like_column(str(right_col)):
                        continue
                    right_values, right_unique = values_for(right_name, right_df, right_col)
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
                    role_specs[hint] = (left_name, str(left_col), right_name, str(right_col), left_unique, right_unique)
                    candidates.append((score, 0, hint))

    support_counts = Counter((role_specs[hint][0], role_specs[hint][2], score) for score, _, hint in candidates)
    candidates = [(score, join_name_prior(*role_specs[hint][:4], left_unique=role_specs[hint][4],
        right_unique=role_specs[hint][5], has_alternative=support_counts[(role_specs[hint][0], role_specs[hint][2], score)] > 1), hint)
        for score, _, hint in candidates]
    groups = defaultdict(list)
    for item in candidates:
        groups[(role_specs[item[2]][0], role_specs[item[2]][2])].append(item)
    candidates = [item for group in groups.values() for item in sorted(group, key=lambda item: (item[0], item[1]), reverse=True)]
    candidates.sort(key=lambda item: item[0], reverse=True)
    hints: List[str] = []
    for _, _, hint in candidates:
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
            sample_values = representative_values(df[column], sample_rows)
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


def _named_join_keys(
    left_name: str,
    left_cols: Sequence[str],
    right_name: str,
    right_cols: Sequence[str],
) -> List[Tuple[str, str]]:
    left_norm = {_normalize_name(col): col for col in left_cols}
    right_norm = {_normalize_name(col): col for col in right_cols}

    left_roots = _table_roots(left_name)
    right_roots = _table_roots(right_name)
    candidates: set[Tuple[str, str]] = set()

    if "id" in left_norm:
        for root in left_roots:
            candidate = f"{root}id"
            if candidate in right_norm:
                candidates.add((left_norm["id"], right_norm[candidate]))

    if "id" in right_norm:
        for root in right_roots:
            candidate = f"{root}id"
            if candidate in left_norm:
                candidates.add((left_norm[candidate], right_norm["id"]))
    if candidates:
        return sorted(candidates)
    # Names provide candidates, not proof of entity identity. Keep alternatives
    # stable rather than silently choosing whichever a set happens to return.
    return [(left_norm[key], right_norm[key]) for key in sorted(left_norm.keys() & right_norm.keys())]


def _common_join_key(
    left_name: str,
    left_cols: Sequence[str],
    right_name: str,
    right_cols: Sequence[str],
) -> Tuple[str, str] | None:
    candidates = _named_join_keys(left_name, left_cols, right_name, right_cols)
    return candidates[0] if len(candidates) == 1 else None


def _execute_duckdb_query(table_frames: Dict[str, pd.DataFrame], sql: str) -> pd.DataFrame:
    conn = duckdb.connect(":memory:")
    try:
        for table_name, df in table_frames.items():
            conn.register(table_name, df)
        return execute_dataframe(conn, sql)
    finally:
        conn.close()


def execute_native_sql(datasource_specs: Sequence[Dict[str, Any]], sql: str) -> pd.DataFrame:
    postgres_config = _postgres_execution_config(datasource_specs)
    if postgres_config is not None:
        return _postgres_query_dataframe(postgres_config, str(sql or ""))
    table_frames = load_native_tables(_execution_datasources(datasource_specs, sql))
    return _execute_duckdb_query(table_frames, sql)


def _execution_datasources(datasource_specs: Sequence[Dict[str, Any]], sql: str) -> Sequence[Dict[str, Any]]:
    """Avoid loading unused local files, without narrowing available SQL sources."""
    tabular = [spec for spec in datasource_specs if not _is_image_spec(spec)]
    if any(datasource_type(spec) not in {'csv', 'parquet', 'sqlite'} or (
            datasource_type(spec) == 'sqlite' and not (spec.get('connection_config') or {}).get('table_name'))
           for spec in tabular):
        return datasource_specs
    try:
        queries = sqlglot.parse(sql, read='duckdb')
        if len(queries) != 1 or not isinstance(queries[0], exp.Query):
            return datasource_specs
        names = set()
        for scope in traverse_scope(queries[0]):
            aliases = set()
            # selected_sources omits SEMI/ANTI operands, which execution still needs.
            for alias, _ in scope.references:
                if alias in aliases or alias not in scope.sources:
                    return datasource_specs
                aliases.add(alias)
                source = scope.sources[alias]
                if not isinstance(source, exp.Table):
                    continue  # CTE/subquery definitions are traversed separately.
                if not isinstance(source.this, exp.Identifier) or source.catalog or source.db not in {'', 'main'}:
                    return datasource_specs  # Dynamic or catalog introspection may depend on every source.
                names.add(source.name.casefold())
    except (sqlglot.errors.SqlglotError, ValueError, TypeError):
        return datasource_specs
    available = {_table_name_from_spec(spec).casefold() for spec in tabular}
    if names - available:
        return datasource_specs
    return [spec for spec in tabular if _table_name_from_spec(spec).casefold() in names]


def run_native_extraction(
    *,
    question: str,
    datasource_specs: Sequence[Dict[str, Any]],
    output_mode: str,
    data_format: str,
) -> Dict[str, Any]:
    table_frames = load_native_tables(datasource_specs)

    sql = _plan_multi_source_sql(question, table_frames)
    result_df = _execute_duckdb_query(table_frames, sql)
    primary_table = next(iter(table_frames))

    result_df = result_df.reset_index(drop=True)
    rows = _rows_from_dataframe(result_df)
    query_result_data = {
        "data": rows,
        "columns": list(result_df.columns),
        "row_count": len(result_df),
    }

    export_data = None
    if output_mode == "data":
        if data_format == "csv":
            export_data = {
                "format": "csv",
                "content": result_df.to_csv(index=False, lineterminator="\n"),
                "data": rows,
                "columns": list(result_df.columns),
                "row_count": len(result_df),
            }
        else:
            export_data = {
                "format": data_format,
                "data": rows,
                "columns": list(result_df.columns),
                "row_count": len(result_df),
            }

    if output_mode == "qa":
        if len(result_df) == 1 and len(result_df.columns) == 1:
            final_answer = f"{result_df.columns[0]} = {result_df.iloc[0, 0]}"
        else:
            final_answer = f"Retrieved {len(result_df)} rows from {primary_table}."
    else:
        final_answer = f"Retrieved {len(result_df)} rows from {primary_table}."

    return {
        "success": True,
        "final_answer": final_answer,
        "last_sql": sql,
        "sql_history": [
            {
                "sql": sql,
                "success": True,
                "row_count": len(result_df),
                "source": "native",
            }
        ],
        "query_result_data": query_result_data,
        "export_data": export_data,
        "error": "",
    }


