"""Analysis-local table snapshots with explicit immutable view handles."""

from __future__ import annotations

from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Any
import uuid

import pandas as pd

from tableflow.core.data_loader import TableReadError, read_table
from tableflow.core.path_utils import resolve_path


@dataclass
class Dataset:
    handle: str
    frame: pd.DataFrame
    source: dict[str, Any]
    lineage: list[dict[str, Any]]
    analysis_scope: dict[str, Any] | None = None

    def metadata(self) -> dict[str, Any]:
        metadata = {
            "dataset_id": self.handle, "rows": len(self.frame),
            "source": deepcopy(self.source), "lineage": deepcopy(self.lineage),
        }
        if self.analysis_scope is not None:
            metadata["analysis_scope"] = deepcopy(self.analysis_scope)
        return metadata


class DatasetSession:
    def __init__(self, workspace_root: str | Path | None = None, *, max_bytes: int = 512 * 1024 * 1024, max_handles: int = 64):
        self.workspace_root = Path(workspace_root).resolve() if workspace_root is not None else None
        self.max_bytes, self.max_handles = max_bytes, max_handles
        self._datasets: dict[str, Dataset] = {}
        self._sources: dict[tuple, str] = {}
        self._views: dict[tuple, str] = {}
        self._bytes = 0

    def _store(self, frame: pd.DataFrame, source: dict[str, Any], lineage: list[dict[str, Any]]) -> Dataset:
        size = int(frame.memory_usage(index=True, deep=True).sum())
        if len(self._datasets) >= self.max_handles or self._bytes + size > self.max_bytes:
            raise TableReadError("analysis dataset memory/handle budget exceeded")
        handle = "dataset://" + uuid.uuid4().hex
        dataset = Dataset(handle, frame, deepcopy(source), deepcopy(lineage))
        self._datasets[handle] = dataset
        self._bytes += size
        return dataset

    def load(self, args: dict[str, Any]) -> Dataset:
        path = str(args.get("path") or "")
        options = {key: args[key] for key in ("sheet", "encoding", "separator", "header_row") if args.get(key) not in (None, "")}
        if path.startswith("dataset://"):
            if options:
                raise TableReadError("a dataset handle already fixes read options; reopen the file to change them")
            if path not in self._datasets:
                raise TableReadError("unknown dataset handle in this analysis session")
            dataset = self._datasets[path]
        else:
            resolved = resolve_path(path, workspace_root=self.workspace_root)
            if resolved is None or not resolved.is_file():
                raise TableReadError("file is absent or outside the analysis workspace")
            if resolved.stat().st_size > self.max_bytes:
                raise TableReadError("file exceeds analysis read budget")
            key = (str(resolved), tuple(sorted(options.items())))
            if key not in self._sources:
                frame = read_table(resolved, workspace_root=self.workspace_root, **options)
                loaded = self._store(frame, frame.attrs["tableflow_source"], [])
                self._sources[key] = loaded.handle
            dataset = self._datasets[self._sources[key]]
            source = dataset.source
            current = resolved.stat()
            if (current.st_size, current.st_mtime_ns) != (source["size_bytes"], source["mtime_ns"]):
                raise TableReadError("source changed since opening; use the existing dataset handle for the pinned snapshot")
        where = str(args.get("where") or "").strip()
        return self.view(dataset, where=where) if where else dataset

    def view(self, dataset: Dataset, *, where: str = "", columns: list[str] | None = None) -> Dataset:
        if not where and not columns:
            return dataset
        key = (dataset.handle, where, tuple(columns or []))
        if key in self._views:
            return self._datasets[self._views[key]]
        frame = dataset.frame
        if where:
            try:
                frame = frame.query(where)
            except Exception as exc:
                raise TableReadError(f"query failed: {exc}") from exc
        if columns:
            missing = [name for name in columns if name not in frame.columns]
            if missing:
                raise TableReadError(f"missing columns: {missing}")
            frame = frame.loc[:, columns]
        operation = {"parent_dataset_id": dataset.handle, "where": where, "columns": columns or [], "rows_input": len(dataset.frame), "rows_output": len(frame)}
        view = self._store(frame.copy(deep=True), dataset.source, [*dataset.lineage, operation])
        if dataset.analysis_scope is not None:
            view.analysis_scope = deepcopy(dataset.analysis_scope)
            view.analysis_scope["derived_view"] = operation
        self._views[key] = view.handle
        return view


ACTIVE_DATASETS: ContextVar[DatasetSession | None] = ContextVar("analysis_datasets", default=None)


def current_session() -> DatasetSession:
    return ACTIVE_DATASETS.get() or DatasetSession()
