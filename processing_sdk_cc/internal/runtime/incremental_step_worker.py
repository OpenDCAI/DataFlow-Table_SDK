from __future__ import annotations

import argparse
import importlib.util
import json
import traceback
from pathlib import Path
from typing import Any

import pandas as pd


def _read_table(path: Path) -> pd.DataFrame:
    suffix = path.suffix.casefold()
    if suffix == ".csv":
        return pd.read_csv(path)
    if suffix in {".tsv", ".txt"}:
        return pd.read_csv(path, sep="\t")
    if suffix in {".parquet", ".pq"}:
        return pd.read_parquet(path)
    if suffix in {".pkl", ".pickle"}:
        value = pd.read_pickle(path)
        if not isinstance(value, pd.DataFrame):
            raise TypeError(f"checkpoint is not a DataFrame: {path}")
        return value
    if suffix in {".json", ".jsonl"}:
        try:
            return pd.read_json(path, lines=suffix == ".jsonl")
        except ValueError:
            return pd.read_json(path, lines=not (suffix == ".jsonl"))
    raise ValueError(f"unsupported tabular input suffix: {path.suffix}")


def _profile(frame: pd.DataFrame | None) -> dict[str, Any]:
    if frame is None:
        return {"present": False, "row_count": 0, "column_count": 0, "columns": []}
    head = frame.head(5).where(pd.notna(frame.head(5)), None)
    try:
        duplicate_row_count = int(frame.duplicated().sum())
    except TypeError:
        duplicate_row_count = int(frame.astype(str).duplicated().sum())
    return {
        "present": True,
        "row_count": int(len(frame)),
        "column_count": int(len(frame.columns)),
        "columns": [str(column) for column in frame.columns],
        "index_type": type(frame.index).__name__,
        "index_name": str(frame.index.name) if frame.index.name is not None else "",
        "index_names": [str(item) if item is not None else "" for item in frame.index.names],
        "dtypes": {str(column): str(dtype) for column, dtype in frame.dtypes.items()},
        "null_counts": {str(column): int(value) for column, value in frame.isna().sum().items()},
        "duplicate_row_count": duplicate_row_count,
        "head": head.to_dict(orient="records"),
    }


def _load_step(code_path: Path):
    spec = importlib.util.spec_from_file_location("dataflow_incremental_step", code_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"unable to import incremental step: {code_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    function = getattr(module, "apply_step", None)
    if not callable(function):
        raise TypeError("step module must define callable apply_step(state, inputs, deps)")
    return function


def run(spec_path: Path) -> int:
    payload = json.loads(spec_path.read_text(encoding="utf-8"))
    report_path = Path(payload["report_path"])
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report: dict[str, Any] = {
        "schema_version": "dataflow.sdk_incremental_step_execution.v1",
        "node_id": str(payload.get("node_id") or ""),
        "ok": False,
    }
    try:
        inputs = {
            str(input_id): _read_table(Path(path))
            for input_id, path in (payload.get("inputs") or {}).items()
        }
        deps = {
            str(node_id): _read_table(Path(path))
            for node_id, path in (payload.get("deps") or {}).items()
        }
        state_id = str(payload.get("state_id") or "")
        state = deps.get(state_id) if state_id in deps else inputs.get(state_id)
        function = _load_step(Path(payload["code_path"]))
        result = function(
            state.copy(deep=True) if isinstance(state, pd.DataFrame) else None,
            {key: value.copy(deep=True) for key, value in inputs.items()},
            {key: value.copy(deep=True) for key, value in deps.items()},
        )
        if not isinstance(result, pd.DataFrame):
            raise TypeError(f"apply_step returned {type(result).__name__}, expected pandas.DataFrame")
        if result.columns.duplicated().any():
            duplicates = [str(item) for item in result.columns[result.columns.duplicated()].tolist()]
            raise ValueError(f"step produced duplicate columns: {duplicates}")
        output_path = Path(payload["output_path"])
        output_path.parent.mkdir(parents=True, exist_ok=True)
        result.to_pickle(output_path)
        report.update(
            {
                "ok": True,
                "state_id": state_id,
                "state_profile": _profile(state),
                "output_profile": _profile(result),
                "output_path": str(output_path),
            }
        )
    except Exception as exc:
        report.update(
            {
                "error_type": type(exc).__name__,
                "error": str(exc),
                "traceback": traceback.format_exc()[-12000:],
            }
        )
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    return 0 if report.get("ok") else 1


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--spec", required=True)
    args = parser.parse_args()
    raise SystemExit(run(Path(args.spec)))


if __name__ == "__main__":
    main()
