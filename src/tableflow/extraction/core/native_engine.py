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


def _to_python_scalar(value: Any) -> Any:
    if hasattr(value, "item"):
        try:
            return value.item()
        except Exception:
            return value
    return value


def _rows_from_dataframe(df: pd.DataFrame) -> List[Dict[str, Any]]:
    records = df.to_dict(orient="records")
    normalized = []
    for row in records:
        normalized.append({key: _to_python_scalar(value) for key, value in row.items()})
    return normalized


def _find_columns_in_question(columns: Sequence[str], question: str) -> List[str]:
    question_norm = _normalize_name(question)
    matched = []
    for column in columns:
        col_norm = _normalize_name(column)
        variants = {col_norm, col_norm + "s"}
        if col_norm.endswith("y") and len(col_norm) > 1:
            variants.add(col_norm[:-1] + "ies")
        if col_norm and any(variant in question_norm for variant in variants):
            matched.append(column)
    return matched


def _split_requested_aliases(raw_aliases: str) -> List[str]:
    aliases: List[str] = []
    current: List[str] = []
    depth = 0
    for char in raw_aliases.strip():
        if char == "(":
            depth += 1
        elif char == ")" and depth > 0:
            depth -= 1
        if char == "," and depth == 0:
            alias = "".join(current).strip().strip(".")
            if alias:
                aliases.append(alias)
            current = []
            continue
        current.append(char)
    alias = "".join(current).strip().strip(".")
    if alias:
        aliases.append(alias)
    return aliases


def _requested_output_aliases(question: str) -> List[str]:
    match = re.search(
        r"Return a CSV(?:\s+[^:\n]+)?\s*:\s*([^\n]+)",
        question or "",
        flags=re.IGNORECASE,
    )
    if not match:
        return []
    return _split_requested_aliases(match.group(1))


def _looks_like_sql(question: str) -> bool:
    text = question or ""
    if re.match(r"^\s*(select|with|describe|pragma)\b", text, flags=re.IGNORECASE):
        return True
    return bool(
        re.match(
            r"^\s*show\s+(tables|schemas|databases|columns|all)\b",
            text,
            flags=re.IGNORECASE,
        )
    )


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


def _plan_sql(question: str, table_name: str, columns: Sequence[str]) -> str:
    if _looks_like_sql(question):
        return question.strip().rstrip(";")

    question_lower = question.lower()
    matched_columns = _find_columns_in_question(columns, question)

    if ("distinct" in question_lower or "unique" in question_lower) and matched_columns:
        target_column = matched_columns[0]
        return f'SELECT DISTINCT "{target_column}" FROM "{table_name}" ORDER BY "{target_column}" ASC'

    if "count" in question_lower and ("row" in question_lower or "record" in question_lower):
        return f'SELECT COUNT(*) AS row_count FROM "{table_name}"'

    if ("average" in question_lower or "avg" in question_lower) and matched_columns:
        target_column = matched_columns[0]
        return f'SELECT AVG("{target_column}") AS avg_{target_column} FROM "{table_name}"'

    if ("sum" in question_lower or "total" in question_lower) and matched_columns:
        target_column = matched_columns[0]
        return f'SELECT SUM("{target_column}") AS total_{target_column} FROM "{table_name}"'

    selected_columns = matched_columns or list(columns)
    quoted_columns = ", ".join(f'"{col}"' for col in selected_columns)
    if "sort" in question_lower or "alphabetical" in question_lower or "alphabetically" in question_lower:
        sort_column = selected_columns[0]
        return f'SELECT {quoted_columns} FROM "{table_name}" ORDER BY "{sort_column}" ASC'

    return f'SELECT {quoted_columns} FROM "{table_name}"'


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


def _quote_identifier(identifier: str) -> str:
    return f'"{identifier}"'


def _build_select_columns(
    question: str,
    table_columns: Dict[str, Sequence[str]],
    aliases: Dict[str, str],
) -> List[str]:
    select_exprs: List[str] = []
    question_lower = question.lower()

    requested_exprs = _build_requested_alias_selects(question, table_columns, aliases)
    if requested_exprs:
        return requested_exprs

    for table_name, columns in table_columns.items():
        matched = _find_columns_in_question(columns, question)
        if matched:
            for column in matched:
                select_exprs.append(f'{aliases[table_name]}.{_quote_identifier(column)} AS "{table_name}_{column}"')

    if select_exprs:
        return select_exprs

    if "join" in question_lower:
        first_table = next(iter(table_columns))
        first_columns = list(table_columns[first_table])[:3]
        return [
            f'{aliases[first_table]}.{_quote_identifier(column)} AS "{first_table}_{column}"'
            for column in first_columns
        ]

    return ["*"]


def _column_alias_score(alias: str, table_name: str, column: str) -> int:
    alias_norm = _normalize_name(alias)
    column_norm = _normalize_name(column)
    table_norm = _normalize_name(table_name)
    if not alias_norm or not column_norm:
        return 0
    if alias_norm == column_norm:
        return 100
    score = 0
    if alias_norm.endswith(column_norm) or column_norm.endswith(alias_norm):
        score += 70
    elif alias_norm in column_norm or column_norm in alias_norm:
        score += 40
    alias_tokens = [token for token in re.split(r"[_\W]+", alias.lower()) if token]
    column_tokens = [token for token in re.split(r"[_\W]+", column.lower()) if token]
    score += 10 * len(set(alias_tokens) & set(column_tokens))
    if table_norm and table_norm in _normalize_name(alias):
        score += 5
    return score


def _best_column_for_alias(
    alias: str,
    table_columns: Dict[str, Sequence[str]],
) -> Tuple[str, str] | None:
    best: Tuple[int, str, str] | None = None
    for table_name, columns in table_columns.items():
        for column in columns:
            score = _column_alias_score(alias, table_name, column)
            if score <= 0:
                continue
            candidate = (score, table_name, column)
            if best is None or candidate[0] > best[0]:
                best = candidate
    if not best or best[0] < 40:
        return None
    return best[1], best[2]


def _build_requested_alias_selects(
    question: str,
    table_columns: Dict[str, Sequence[str]],
    aliases: Dict[str, str],
) -> List[str]:
    requested_aliases = _requested_output_aliases(question)
    if not requested_aliases:
        return []
    select_exprs: List[str] = []
    for alias in requested_aliases:
        ref = _best_column_for_alias(alias, table_columns)
        if not ref:
            continue
        table_name, column = ref
        select_exprs.append(f'{aliases[table_name]}.{_quote_identifier(column)} AS "{alias}"')
    return select_exprs


def _requested_alias_refs(question: str, table_columns: Dict[str, Sequence[str]]) -> List[Tuple[str, str]]:
    refs: List[Tuple[str, str]] = []
    for alias in _requested_output_aliases(question):
        ref = _best_column_for_alias(alias, table_columns)
        if ref and ref not in refs:
            refs.append(ref)
    return refs


def _singularize_word(word: str) -> str:
    word = word.lower().strip()
    if word.endswith("ies") and len(word) > 3:
        return word[:-3] + "y"
    if word.endswith("s") and len(word) > 1:
        return word[:-1]
    return word


def _numeric_filter_hints(question: str) -> List[Tuple[str, str, str]]:
    q_lower = (question or "").lower()
    patterns = [
        (r"\b(more than|greater than|over|above)\s+(-?\d+(?:\.\d+)?)\s+([a-zA-Z_]+)", ">"),
        (r"\b(at least|no less than)\s+(-?\d+(?:\.\d+)?)\s+([a-zA-Z_]+)", ">="),
        (r"\b(less than|fewer than|under|below)\s+(-?\d+(?:\.\d+)?)\s+([a-zA-Z_]+)", "<"),
        (r"\b(at most|no more than)\s+(-?\d+(?:\.\d+)?)\s+([a-zA-Z_]+)", "<="),
    ]
    hints: List[Tuple[str, str, str]] = []
    for pattern, operator in patterns:
        for match in re.finditer(pattern, q_lower):
            hints.append((_singularize_word(match.group(3)), operator, match.group(2)))
    return hints


def _best_numeric_filter_column(
    hint_word: str,
    table_frames: Dict[str, pd.DataFrame],
) -> Tuple[str, str] | None:
    hint_norm = _normalize_name(hint_word)
    best: Tuple[int, str, str] | None = None
    for table_name, df in table_frames.items():
        for column in df.columns:
            column_norm = _normalize_name(str(column))
            if not column_norm:
                continue
            series = df[column]
            numeric_like = pd.api.types.is_numeric_dtype(series)
            if not numeric_like:
                coerced = pd.to_numeric(series.dropna().head(20), errors="coerce")
                numeric_like = not coerced.empty and coerced.notna().mean() >= 0.8
            if not numeric_like:
                continue
            score = 0
            if hint_norm and hint_norm in column_norm:
                score += 100
            elif hint_norm and column_norm in hint_norm:
                score += 60
            if "count" in column_norm or "number" in column_norm:
                score += 10
            if score <= 0:
                continue
            candidate = (score, table_name, str(column))
            if best is None or candidate[0] > best[0]:
                best = candidate
    if not best:
        return None
    return best[1], best[2]


def _numeric_filter_refs(
    question: str,
    table_frames: Dict[str, pd.DataFrame],
) -> List[Tuple[str, str]]:
    refs: List[Tuple[str, str]] = []
    for hint_word, _operator, _value in _numeric_filter_hints(question):
        ref = _best_numeric_filter_column(hint_word, table_frames)
        if ref and ref not in refs:
            refs.append(ref)
    return refs


def _build_where_clause(
    question: str,
    table_frames: Dict[str, pd.DataFrame],
    aliases: Dict[str, str],
) -> str:
    conditions: List[str] = []
    for hint_word, operator, value in _numeric_filter_hints(question):
        ref = _best_numeric_filter_column(hint_word, table_frames)
        if not ref:
            continue
        table_name, column = ref
        conditions.append(f'{aliases[table_name]}.{_quote_identifier(column)} {operator} {value}')
    if not conditions:
        return ""
    return " WHERE " + " AND ".join(conditions)


def _preferred_order_column(question: str, table_columns: Dict[str, Sequence[str]]) -> Tuple[str, str] | None:
    matched: List[Tuple[str, str]] = []
    for table_name, columns in table_columns.items():
        for column in _find_columns_in_question(columns, question):
            matched.append((table_name, column))

    if not matched:
        return None

    question_lower = question.lower()
    numeric_hints = ("amount", "total", "count", "qty", "quantity", "price", "score", "age")
    if any(hint in question_lower for hint in numeric_hints):
        for table_name, column in matched:
            column_lower = column.lower()
            if any(hint in column_lower for hint in numeric_hints):
                return table_name, column

    return matched[-1]


def _collect_column_refs(question: str, table_columns: Dict[str, Sequence[str]]) -> List[Tuple[str, str]]:
    refs: List[Tuple[str, str]] = []
    for table_name, columns in table_columns.items():
        for column in _find_columns_in_question(columns, question):
            refs.append((table_name, column))
    return refs


def _required_column_refs(
    question: str,
    table_columns: Dict[str, Sequence[str]],
    table_frames: Dict[str, pd.DataFrame],
) -> List[Tuple[str, str]]:
    refs: List[Tuple[str, str]] = []
    for ref in (
        _collect_column_refs(question, table_columns)
        + _requested_alias_refs(question, table_columns)
        + _numeric_filter_refs(question, table_frames)
    ):
        if ref not in refs:
            refs.append(ref)
    return refs


def _infer_join_edges(table_frames: Dict[str, pd.DataFrame]) -> Dict[Tuple[str, str], Tuple[str, str]]:
    table_names = list(table_frames.keys())
    edges: Dict[Tuple[str, str], Tuple[str, str]] = {}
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
                edges[(left_name, right_name)] = join_key
                edges[(right_name, left_name)] = (join_key[1], join_key[0])
    return edges


def _build_join_sequence(
    table_frames: Dict[str, pd.DataFrame],
    refs: List[Tuple[str, str]],
) -> Tuple[List[str], Dict[str, str], List[Tuple[str, str, str, str]]] | None:
    table_names = list(table_frames.keys())
    if not table_names:
        return None

    ref_counts: Dict[str, int] = {name: 0 for name in table_names}
    for table_name, _ in refs:
        ref_counts[table_name] = ref_counts.get(table_name, 0) + 1

    join_edges = _infer_join_edges(table_frames)
    start_table = sorted(table_names, key=lambda name: (ref_counts.get(name, 0), len(table_frames[name].columns)), reverse=True)[0]

    joined = [start_table]
    remaining = [name for name in table_names if name != start_table]
    join_plan: List[Tuple[str, str, str, str]] = []

    while remaining:
        best_candidate = None
        best_score = -1
        best_join = None

        for candidate in remaining:
            for existing in joined:
                join_key = join_edges.get((existing, candidate))
                if not join_key:
                    continue
                score = ref_counts.get(candidate, 0) + ref_counts.get(existing, 0)
                if score > best_score:
                    best_score = score
                    best_candidate = candidate
                    best_join = (existing, candidate, join_key[0], join_key[1])

        if not best_candidate or not best_join:
            return None

        join_plan.append(best_join)
        joined.append(best_candidate)
        remaining.remove(best_candidate)

    aliases = {table_name: f"t{index}" for index, table_name in enumerate(joined, start=1)}
    return joined, aliases, join_plan


def _requested_limit(question: str) -> int | None:
    q_lower = question.lower()
    match = re.search(r"\btop\s*(\d+)\b", q_lower) or re.search(r"前\s*(\d+)\s*(条|名|个)?", question)
    if match:
        return int(match.group(1))
    return None


def _determine_aggregation(
    question: str,
    refs: List[Tuple[str, str]],
    table_frames: Dict[str, pd.DataFrame],
) -> Tuple[str | None, Tuple[str, str] | None, List[Tuple[str, str]]]:
    q_lower = question.lower()
    agg_func = None
    if "count" in q_lower or "数量" in question or "个数" in question:
        agg_func = "count"
    elif any(word in q_lower for word in ("sum", "total")) or any(word in question for word in ("总额", "总计", "合计", "汇总")):
        agg_func = "sum"
    elif any(word in q_lower for word in ("avg", "average")) or "平均" in question:
        agg_func = "avg"
    elif any(word in q_lower for word in ("max", "highest")) or "最大" in question:
        agg_func = "max"
    elif any(word in q_lower for word in ("min", "lowest")) or "最小" in question:
        agg_func = "min"

    metric_ref = None
    group_refs: List[Tuple[str, str]] = []
    if agg_func:
        numeric_hints = ("amount", "total", "count", "qty", "quantity", "price", "score", "age", "销售额", "金额", "数量")
        for table_name, column in refs:
            series = table_frames[table_name][column]
            column_lower = column.lower()
            if metric_ref is None and (
                pd.api.types.is_numeric_dtype(series)
                or any(hint in column_lower for hint in numeric_hints)
            ):
                metric_ref = (table_name, column)
            else:
                group_refs.append((table_name, column))
    return agg_func, metric_ref, group_refs


def _build_select_for_analysis(
    question: str,
    table_frames: Dict[str, pd.DataFrame],
    aliases: Dict[str, str],
) -> Tuple[str, str, str]:
    refs = _collect_column_refs(question, {name: list(df.columns) for name, df in table_frames.items()})
    agg_func, metric_ref, group_refs = _determine_aggregation(question, refs, table_frames)

    if agg_func:
        if not group_refs and refs:
            group_refs = [ref for ref in refs if ref != metric_ref]

        select_parts: List[str] = []
        group_by_parts: List[str] = []
        for table_name, column in group_refs:
            select_parts.append(f'{aliases[table_name]}.{_quote_identifier(column)} AS "{table_name}_{column}"')
            group_by_parts.append(f'{aliases[table_name]}.{_quote_identifier(column)}')

        if agg_func == "count":
            select_parts.append("COUNT(*) AS total_count")
            order_by = " ORDER BY total_count DESC"
        elif metric_ref:
            table_name, column = metric_ref
            metric_expr = f'{aliases[table_name]}.{_quote_identifier(column)}'
            alias = f"{agg_func}_{column}"
            select_parts.append(f"{agg_func.upper()}({metric_expr}) AS {alias}")
            order_by = f" ORDER BY {alias} DESC"
        else:
            select_parts.append("COUNT(*) AS total_count")
            order_by = " ORDER BY total_count DESC"

        group_by_clause = ""
        if group_by_parts:
            group_by_clause = " GROUP BY " + ", ".join(group_by_parts)
        return ", ".join(select_parts), group_by_clause, order_by

    select_exprs = _build_select_columns(question, {name: list(df.columns) for name, df in table_frames.items()}, aliases)
    order_clause = ""
    q_lower = question.lower()
    if "descending" in q_lower or "desc" in q_lower or "highest" in q_lower:
        preferred = _preferred_order_column(question, {name: list(df.columns) for name, df in table_frames.items()})
        if preferred:
            table_name, target = preferred
            order_clause = f' ORDER BY {aliases[table_name]}.{_quote_identifier(target)} DESC'
    elif "alphabetical" in q_lower or "alphabetically" in q_lower or "sorted" in q_lower or "ascending" in q_lower:
        preferred = _preferred_order_column(question, {name: list(df.columns) for name, df in table_frames.items()})
        if preferred:
            table_name, target = preferred
            order_clause = f' ORDER BY {aliases[table_name]}.{_quote_identifier(target)} ASC'
    return ", ".join(select_exprs), "", order_clause


def _plan_constrained_single_source_sql(question: str, table_name: str, table_frame: pd.DataFrame) -> str:
    table_frames = {table_name: table_frame}
    aliases = {table_name: "t1"}
    select_clause, group_by_clause, order_clause = _build_select_for_analysis(question, table_frames, aliases)
    where_clause = _build_where_clause(question, table_frames, aliases)
    distinct_prefix = "DISTINCT " if ("distinct" in question.lower() or "unique" in question.lower()) and "GROUP BY" not in group_by_clause else ""
    limit_clause = ""
    requested_limit = _requested_limit(question)
    if requested_limit is not None:
        limit_clause = f" LIMIT {requested_limit}"
    return f'SELECT {distinct_prefix}{select_clause} FROM {_quote_identifier(table_name)} {aliases[table_name]}{where_clause}{group_by_clause}{order_clause}{limit_clause}'


def _plan_multi_source_sql(question: str, table_frames: Dict[str, pd.DataFrame]) -> str:
    if _looks_like_sql(question):
        return question.strip().rstrip(";")

    table_names = list(table_frames.keys())
    table_columns = {name: list(df.columns) for name, df in table_frames.items()}
    question_lower = question.lower()
    requested_aliases = _requested_output_aliases(question)
    numeric_hints = _numeric_filter_hints(question)
    required_refs = _required_column_refs(question, table_columns, table_frames)

    if len(table_names) == 1:
        table_name = table_names[0]
        if requested_aliases or numeric_hints:
            return _plan_constrained_single_source_sql(question, table_name, table_frames[table_name])
        return _plan_sql(question, table_name, table_columns[table_name])

    mentioned_tables = [name for name in table_names if _normalize_name(name) in _normalize_name(question)]
    if len(mentioned_tables) == 1 and "join" not in question_lower:
        table_name = mentioned_tables[0]
        if requested_aliases or numeric_hints:
            if required_refs and all(ref_table == table_name for ref_table, _ in required_refs):
                return _plan_constrained_single_source_sql(question, table_name, table_frames[table_name])
        else:
            return _plan_sql(question, table_name, table_columns[table_name])

    join_sequence = _build_join_sequence(table_frames, required_refs)
    if join_sequence:
        ordered_tables, aliases, join_plan = join_sequence
        select_clause, group_by_clause, order_clause = _build_select_for_analysis(question, table_frames, aliases)
        where_clause = _build_where_clause(question, table_frames, aliases)

        from_clause = f'FROM {_quote_identifier(ordered_tables[0])} {aliases[ordered_tables[0]]}'
        joined_tables = {ordered_tables[0]}
        for left_name, right_name, left_key, right_key in join_plan:
            left_alias = aliases[left_name]
            right_alias = aliases[right_name]
            if right_name not in joined_tables:
                from_clause += (
                    f' JOIN {_quote_identifier(right_name)} {right_alias}'
                    f' ON {left_alias}.{_quote_identifier(left_key)} = {right_alias}.{_quote_identifier(right_key)}'
                )
                joined_tables.add(right_name)

        distinct_prefix = "DISTINCT " if ("distinct" in question_lower or "unique" in question_lower) and "GROUP BY" not in group_by_clause else ""
        limit_clause = ""
        requested_limit = _requested_limit(question)
        if requested_limit is not None:
            limit_clause = f" LIMIT {requested_limit}"

        return f"SELECT {distinct_prefix}{select_clause} {from_clause}{where_clause}{group_by_clause}{order_clause}{limit_clause}"

    first_table = table_names[0]
    return _plan_sql(question, first_table, table_columns[first_table])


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

