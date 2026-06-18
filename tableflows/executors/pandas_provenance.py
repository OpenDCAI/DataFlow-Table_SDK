from __future__ import annotations

from pathlib import Path


def sitecustomize_source() -> str:
    return r'''
from __future__ import annotations

import atexit
import json
import os
from pathlib import Path

EVENTS = []
INPUT_FILES_READ = []
COLUMNS_USED = set()
OPERATORS_OBSERVED = set()
JOINS_PERFORMED = []
GROUPBY_KEYS = []
AGGREGATION_FUNCTIONS = []
NUMERIC_FORMULAS = []
SORT_KEYS = []
TOP_K = None
FALLBACKS = []
FALLBACK_VALUES = []
FINAL_PROJECTION_COLUMNS = []
OUTPUT_PATH = ""


def _jsonable(value):
    try:
        json.dumps(value)
        return value
    except Exception:
        return repr(value)


def _listify(value):
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    return [_jsonable(value)]


def _columns_of(df):
    try:
        return [str(col) for col in df.columns]
    except Exception:
        return []


def _record(event_type, **payload):
    EVENTS.append({"event_type": event_type, **{key: _jsonable(value) for key, value in payload.items()}})


def _dump():
    global OUTPUT_PATH
    payload = {
        "schema_version": "contract_centered.runtime_provenance.v1",
        "synthesized": False,
        "runtime_instrumented": True,
        "input_files_read": sorted(set(INPUT_FILES_READ)),
        "columns_used": sorted(str(col) for col in COLUMNS_USED),
        "operators_observed": sorted(OPERATORS_OBSERVED),
        "joins_performed": JOINS_PERFORMED,
        "groupby_keys": GROUPBY_KEYS,
        "aggregation_functions": AGGREGATION_FUNCTIONS,
        "numeric_formulas": NUMERIC_FORMULAS,
        "sort_keys": SORT_KEYS,
        "top_k": TOP_K,
        "fallbacks": FALLBACKS,
        "fallback_values": FALLBACK_VALUES,
        "final_projection_columns": FINAL_PROJECTION_COLUMNS,
        "output_path": OUTPUT_PATH,
        "events": EVENTS,
    }
    try:
        target = Path(os.environ.get("DF_RUNTIME_PROVENANCE_PATH", "output.runtime_provenance.json"))
        target.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


atexit.register(_dump)

try:
    import pandas as _pd
    from pandas.core.groupby.generic import DataFrameGroupBy as _DataFrameGroupBy
    from pandas.core.groupby.generic import SeriesGroupBy as _SeriesGroupBy

    _orig_read_csv = _pd.read_csv
    _orig_merge_func = _pd.merge
    _orig_df_merge = _pd.DataFrame.merge
    _orig_df_groupby = _pd.DataFrame.groupby
    _orig_df_sort_values = _pd.DataFrame.sort_values
    _orig_df_fillna = _pd.DataFrame.fillna
    _orig_df_to_csv = _pd.DataFrame.to_csv
    _orig_df_pivot_table = _pd.DataFrame.pivot_table
    _orig_concat = _pd.concat
    _orig_groupby_agg = _DataFrameGroupBy.agg
    _orig_groupby_sum = _DataFrameGroupBy.sum
    _orig_groupby_mean = _DataFrameGroupBy.mean
    _orig_groupby_count = _DataFrameGroupBy.count
    _orig_groupby_size = _DataFrameGroupBy.size
    _orig_series_groupby_agg = _SeriesGroupBy.agg
    _orig_series_groupby_sum = _SeriesGroupBy.sum
    _orig_series_groupby_mean = _SeriesGroupBy.mean
    _orig_series_groupby_count = _SeriesGroupBy.count

    def _read_csv_wrapper(filepath_or_buffer, *args, **kwargs):
        OPERATORS_OBSERVED.add("read_csv")
        name = str(filepath_or_buffer)
        INPUT_FILES_READ.append(Path(name).name)
        _record("read_csv", path=name)
        df = _orig_read_csv(filepath_or_buffer, *args, **kwargs)
        COLUMNS_USED.update(_columns_of(df))
        return df

    def _merge_payload(how=None, on=None, left_on=None, right_on=None, **kwargs):
        return {
            "how": how or kwargs.get("how") or "inner",
            "on": _listify(on or kwargs.get("on")),
            "left_on": _listify(left_on or kwargs.get("left_on")),
            "right_on": _listify(right_on or kwargs.get("right_on")),
        }

    def _pd_merge_wrapper(left, right, *args, **kwargs):
        OPERATORS_OBSERVED.add("merge")
        payload = _merge_payload(**kwargs)
        JOINS_PERFORMED.append(payload)
        COLUMNS_USED.update(_columns_of(left))
        COLUMNS_USED.update(_columns_of(right))
        _record("merge", **payload)
        return _orig_merge_func(left, right, *args, **kwargs)

    def _df_merge_wrapper(self, right, *args, **kwargs):
        OPERATORS_OBSERVED.add("merge")
        payload = _merge_payload(**kwargs)
        JOINS_PERFORMED.append(payload)
        COLUMNS_USED.update(_columns_of(self))
        COLUMNS_USED.update(_columns_of(right))
        _record("merge", **payload)
        return _orig_df_merge(self, right, *args, **kwargs)

    def _df_groupby_wrapper(self, by=None, *args, **kwargs):
        OPERATORS_OBSERVED.add("groupby")
        keys = _listify(by if by is not None else kwargs.get("by"))
        GROUPBY_KEYS.append(keys)
        COLUMNS_USED.update(str(key) for key in keys)
        _record("groupby", by=keys)
        return _orig_df_groupby(self, by=by, *args, **kwargs)

    def _agg_payload(func):
        OPERATORS_OBSERVED.add("agg")
        if isinstance(func, dict):
            payload = {str(key): _jsonable(value) for key, value in func.items()}
        else:
            payload = _jsonable(func)
        AGGREGATION_FUNCTIONS.append(payload)
        _record("aggregate", func=payload)

    def _groupby_agg_wrapper(self, func=None, *args, **kwargs):
        _agg_payload(func if func is not None else kwargs)
        return _orig_groupby_agg(self, func=func, *args, **kwargs)

    def _series_groupby_agg_wrapper(self, func=None, *args, **kwargs):
        _agg_payload(func if func is not None else kwargs)
        return _orig_series_groupby_agg(self, func=func, *args, **kwargs)

    def _groupby_sum_wrapper(self, *args, **kwargs):
        _agg_payload("sum")
        return _orig_groupby_sum(self, *args, **kwargs)

    def _groupby_mean_wrapper(self, *args, **kwargs):
        _agg_payload("mean")
        return _orig_groupby_mean(self, *args, **kwargs)

    def _groupby_count_wrapper(self, *args, **kwargs):
        _agg_payload("count")
        return _orig_groupby_count(self, *args, **kwargs)

    def _groupby_size_wrapper(self, *args, **kwargs):
        _agg_payload("size")
        return _orig_groupby_size(self, *args, **kwargs)

    def _series_groupby_sum_wrapper(self, *args, **kwargs):
        _agg_payload("sum")
        return _orig_series_groupby_sum(self, *args, **kwargs)

    def _series_groupby_mean_wrapper(self, *args, **kwargs):
        _agg_payload("mean")
        return _orig_series_groupby_mean(self, *args, **kwargs)

    def _series_groupby_count_wrapper(self, *args, **kwargs):
        _agg_payload("count")
        return _orig_series_groupby_count(self, *args, **kwargs)

    def _df_sort_values_wrapper(self, by, *args, **kwargs):
        OPERATORS_OBSERVED.add("sort_values")
        ascending = kwargs.get("ascending", True)
        keys = _listify(by)
        directions = _listify(ascending)
        rules = []
        for idx, key in enumerate(keys):
            direction_value = directions[idx] if idx < len(directions) else directions[0] if directions else True
            rules.append({"column": str(key), "direction": "asc" if bool(direction_value) else "desc"})
        SORT_KEYS.extend(rules)
        COLUMNS_USED.update(str(key) for key in keys)
        _record("sort_values", by=rules)
        return _orig_df_sort_values(self, by, *args, **kwargs)

    def _df_fillna_wrapper(self, value=None, *args, **kwargs):
        OPERATORS_OBSERVED.add("fillna")
        FALLBACKS.append({"value": _jsonable(value), "method": kwargs.get("method")})
        if value is not None:
            FALLBACK_VALUES.append(_jsonable(value))
        _record("fillna", value=_jsonable(value), method=kwargs.get("method"))
        return _orig_df_fillna(self, value=value, *args, **kwargs)

    def _df_to_csv_wrapper(self, path_or_buf=None, *args, **kwargs):
        OPERATORS_OBSERVED.add("to_csv")
        global OUTPUT_PATH, FINAL_PROJECTION_COLUMNS
        OUTPUT_PATH = str(path_or_buf or "")
        FINAL_PROJECTION_COLUMNS = _columns_of(self)
        _record("to_csv", path=OUTPUT_PATH, columns=FINAL_PROJECTION_COLUMNS)
        return _orig_df_to_csv(self, path_or_buf=path_or_buf, *args, **kwargs)

    def _df_pivot_table_wrapper(self, *args, **kwargs):
        OPERATORS_OBSERVED.add("pivot_table")
        index = _listify(kwargs.get("index"))
        columns = _listify(kwargs.get("columns"))
        values = _listify(kwargs.get("values"))
        aggfunc = kwargs.get("aggfunc", "mean")
        GROUPBY_KEYS.append(index + columns)
        AGGREGATION_FUNCTIONS.append({"pivot_table": _jsonable(aggfunc), "values": values})
        _record("pivot_table", index=index, columns=columns, values=values, aggfunc=_jsonable(aggfunc))
        return _orig_df_pivot_table(self, *args, **kwargs)

    def _concat_wrapper(objs, *args, **kwargs):
        OPERATORS_OBSERVED.add("concat")
        _record("concat", axis=kwargs.get("axis", 0))
        return _orig_concat(objs, *args, **kwargs)

    _pd.read_csv = _read_csv_wrapper
    _pd.merge = _pd_merge_wrapper
    _pd.concat = _concat_wrapper
    _pd.DataFrame.merge = _df_merge_wrapper
    _pd.DataFrame.groupby = _df_groupby_wrapper
    _pd.DataFrame.sort_values = _df_sort_values_wrapper
    _pd.DataFrame.fillna = _df_fillna_wrapper
    _pd.DataFrame.to_csv = _df_to_csv_wrapper
    _pd.DataFrame.pivot_table = _df_pivot_table_wrapper
    _DataFrameGroupBy.agg = _groupby_agg_wrapper
    _DataFrameGroupBy.sum = _groupby_sum_wrapper
    _DataFrameGroupBy.mean = _groupby_mean_wrapper
    _DataFrameGroupBy.count = _groupby_count_wrapper
    _DataFrameGroupBy.size = _groupby_size_wrapper
    _SeriesGroupBy.agg = _series_groupby_agg_wrapper
    _SeriesGroupBy.sum = _series_groupby_sum_wrapper
    _SeriesGroupBy.mean = _series_groupby_mean_wrapper
    _SeriesGroupBy.count = _series_groupby_count_wrapper
except Exception as _provenance_patch_error:
    _record("provenance_patch_failed", error=repr(_provenance_patch_error))
'''


def install_pandas_provenance(work_dir: str | Path) -> Path:
    path = Path(work_dir) / "sitecustomize.py"
    path.write_text(sitecustomize_source(), encoding="utf-8", newline="\n")
    return path
