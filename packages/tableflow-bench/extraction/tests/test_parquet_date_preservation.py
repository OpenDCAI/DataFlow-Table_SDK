from datetime import date

import duckdb
import pandas as pd

from tableflow.core.data_loader import load_table
from tableflow.extraction.core.native_engine import execute_native_sql


def parquet(tmp_path):
    path = tmp_path / 'dates.parquet'
    with duckdb.connect() as db:
        db.execute("COPY (SELECT DATE '2024-01-02' AS event_date, TIMESTAMP '2024-01-02 12:34:56' AS event_time "
                   "UNION ALL SELECT NULL::DATE, NULL::TIMESTAMP) TO ? (FORMAT PARQUET)", [str(path)])
    return path


def test_date_remains_date_when_loaded_into_sql(tmp_path):
    path = parquet(tmp_path)
    frame = load_table(path)
    assert type(frame.loc[0, 'event_date']) is date
    spec = {'name': 'events', 'type': 'parquet', 'connection_config': {'file_path': str(path), 'table_name': 'events'}}
    actual = execute_native_sql([spec], 'SELECT typeof(event_date) AS kind, CAST(event_date AS VARCHAR) AS value '
                                      'FROM events WHERE event_date IS NOT NULL')
    assert actual.to_dict('records') == [{'kind': 'DATE', 'value': '2024-01-02'}]
    assert isinstance(frame.loc[0, 'event_time'], pd.Timestamp)
    assert pd.isna(frame.loc[1, 'event_date']) and pd.isna(frame.loc[1, 'event_time'])


def test_duckdb_fallback_also_preserves_date(tmp_path, monkeypatch):
    path = parquet(tmp_path)
    def unsupported(*args, **kwargs):
        raise ValueError('Simulated unsupported Arrow encoding')
    monkeypatch.setattr(pd, 'read_parquet', unsupported)
    frame = load_table(path)
    assert type(frame.loc[0, 'event_date']) is date
    assert isinstance(frame.loc[0, 'event_time'], pd.Timestamp)


def test_older_pandas_reader_does_not_receive_new_keyword(tmp_path, monkeypatch):
    path = parquet(tmp_path)
    seen = []
    def older_reader(path):
        seen.append(path)
        return pd.DataFrame({'event_date': [date(2024, 1, 2)]})
    monkeypatch.setattr(pd, 'read_parquet', older_reader)
    assert type(load_table(path).loc[0, 'event_date']) is date
    assert seen == [path]
