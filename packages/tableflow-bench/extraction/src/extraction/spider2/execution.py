"""Credentialed, resumable execution of generated Spider SQL into CSV files.

This module deliberately knows nothing about gold SQL or reference result
files.  It accepts agent-produced SQL and writes one CSV per task; the official
Spider evaluator later compares those CSV files in its documented
``exec_result`` mode.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Iterable

import pandas as pd

from .models import SpiderTask
from .sampling import load_tasks


@dataclass
class SpiderExecutionRecord:
    task_id: str
    database: str
    dialect: str
    elapsed_seconds: float
    csv_path: str | None = None
    bytes_processed: int | None = None
    error_class: str | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _append_record(path: Path, record: SpiderExecutionRecord) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record.to_dict(), ensure_ascii=False) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def _completed_task_ids(path: Path) -> set[str]:
    if not path.is_file():
        return set()
    completed: set[str] = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        if not row.get("error_class"):
            completed.add(str(row["task_id"]))
    return completed


def _read_sql(sql_directory: Path, task_id: str) -> str:
    path = sql_directory / f"{task_id}.sql"
    if not path.is_file():
        raise FileNotFoundError(f"Generated SQL is missing: {path}")
    sql = path.read_text(encoding="utf-8").strip()
    if not sql:
        raise ValueError(f"Generated SQL is empty: {path}")
    return sql


def _sqlite_dataframe(task: SpiderTask, sql: str, spider_root: Path) -> tuple[pd.DataFrame, int | None]:
    database = spider_root / "resource" / "databases" / "spider2-localdb" / f"{task.database}.sqlite"
    if not database.is_file():
        raise FileNotFoundError(f"SQLite database is missing: {database}")
    source = sqlite3.connect(database)
    isolated = sqlite3.connect(":memory:")
    try:
        source.backup(isolated)
        return pd.read_sql_query(sql, isolated), None
    finally:
        isolated.close()
        source.close()


def _bigquery_dataframe(sql: str, credential_path: Path) -> tuple[pd.DataFrame, int | None]:
    from google.cloud import bigquery
    from google.oauth2 import service_account

    credentials = service_account.Credentials.from_service_account_file(str(credential_path))
    client = bigquery.Client(credentials=credentials, project=credentials.project_id)
    query_job = client.query(sql)
    return query_job.result().to_dataframe(), int(query_job.total_bytes_processed or 0)


def _snowflake_dataframe(sql: str, credential_path: Path) -> tuple[pd.DataFrame, int | None]:
    import snowflake.connector

    configuration = json.loads(credential_path.read_text(encoding="utf-8"))
    required = {"username", "password", "account", "role", "warehouse"}
    missing = sorted(required.difference(configuration))
    if missing:
        raise ValueError(f"Snowflake credential is missing required fields: {', '.join(missing)}")
    connection = snowflake.connector.connect(
        user=configuration["username"],
        password=configuration["password"],
        account=configuration["account"],
        role=configuration["role"],
        warehouse=configuration["warehouse"],
    )
    cursor = connection.cursor()
    try:
        cursor.execute(sql)
        if cursor.description is None:
            return pd.DataFrame(), None
        columns = [item[0] for item in cursor.description]
        return pd.DataFrame(cursor.fetchall(), columns=columns), None
    finally:
        cursor.close()
        connection.close()


def execute_sql_to_csv(
    task: SpiderTask,
    sql: str,
    *,
    spider_root: str | Path,
    bigquery_credential: str | Path | None,
    snowflake_credential: str | Path | None,
) -> tuple[pd.DataFrame, int | None]:
    """Execute one task only through its declared public dialect."""

    root = Path(spider_root)
    if task.dialect == "sqlite":
        return _sqlite_dataframe(task, sql, root)
    if task.dialect == "bigquery":
        if not bigquery_credential:
            raise ValueError("BigQuery credential is required for this task.")
        credential = Path(bigquery_credential)
        if not credential.is_file():
            raise FileNotFoundError(f"BigQuery credential is missing: {credential}")
        return _bigquery_dataframe(sql, credential)
    if not snowflake_credential:
        raise ValueError("Snowflake credential is required for this task.")
    credential = Path(snowflake_credential)
    if not credential.is_file():
        raise FileNotFoundError(f"Snowflake credential is missing: {credential}")
    return _snowflake_dataframe(sql, credential)


def execute_tasks(
    *,
    data_path: str | Path,
    spider_root: str | Path,
    task_ids: Iterable[str],
    sql_directory: str | Path,
    csv_directory: str | Path,
    output_path: str | Path,
    bigquery_credential: str | Path | None = None,
    snowflake_credential: str | Path | None = None,
    resume: bool = False,
) -> list[SpiderExecutionRecord]:
    """Execute agent SQL one task at a time and fsync an audit record."""

    tasks = {task.instance_id: task for task in load_tasks(data_path)}
    sql_root = Path(sql_directory)
    csv_root = Path(csv_directory)
    output = Path(output_path)
    completed = _completed_task_ids(output) if resume else set()
    records: list[SpiderExecutionRecord] = []
    for task_id in task_ids:
        task = tasks.get(str(task_id))
        if task is None:
            raise ValueError(f"Task {task_id!r} is not present in public Spider data.")
        if task.instance_id in completed:
            continue
        started = time.perf_counter()
        try:
            dataframe, bytes_processed = execute_sql_to_csv(
                task,
                _read_sql(sql_root, task.instance_id),
                spider_root=spider_root,
                bigquery_credential=bigquery_credential,
                snowflake_credential=snowflake_credential,
            )
            csv_path = csv_root / f"{task.instance_id}.csv"
            csv_path.parent.mkdir(parents=True, exist_ok=True)
            dataframe.to_csv(csv_path, index=False)
            record = SpiderExecutionRecord(
                task_id=task.instance_id,
                database=task.database,
                dialect=task.dialect,
                elapsed_seconds=time.perf_counter() - started,
                csv_path=str(csv_path),
                bytes_processed=bytes_processed,
            )
        except Exception as exc:
            record = SpiderExecutionRecord(
                task_id=task.instance_id,
                database=task.database,
                dialect=task.dialect,
                elapsed_seconds=time.perf_counter() - started,
                error_class="execution_failure",
                error=str(exc)[-8000:],
            )
        _append_record(output, record)
        records.append(record)
    return records
