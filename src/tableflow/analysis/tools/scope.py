"""Bounded category inventories and explicit analysis-scope declarations."""

from copy import deepcopy
import json
import math
import uuid

import pandas as pd


def _scalar(value):
    if value is pd.NA or value is pd.NaT or value is None:
        return None
    if hasattr(value, "item"):
        value = value.item()
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value if isinstance(value, (str, int, float, bool)) else str(value)


def category_inventory(frame, dimensions=None, *, column_limit=12, level_limit=8):
    """Counts cover the full frame; previews never imply all categories are shown."""
    selected = dimensions
    if selected is None:
        selected = [column for column in frame.columns
                    if pd.api.types.is_string_dtype(frame[column].dtype)
                    or isinstance(frame[column].dtype, pd.CategoricalDtype)
                    or pd.api.types.is_bool_dtype(frame[column].dtype)]
    output, used = [], 0
    for column in selected[:column_limit]:
        series = frame[column]
        counts = series.value_counts(dropna=False)
        item = {"column": str(column), "distinct_non_null": int(series.nunique(dropna=True)),
                "missing_rows": int(series.isna().sum()),
                "levels": [{"value": _scalar(value), "rows": int(count)} for value, count in counts.head(level_limit).items()],
                "levels_truncated": len(counts) > level_limit}
        size = len(json.dumps(item, ensure_ascii=False).encode())
        if used + size > 6000:
            break
        output.append(item); used += size
    return {"columns": output, "columns_omitted": len(selected) - len(output),
            "counts_scope": "all_rows_of_this_dataset", "does_not_validate_user_intent": True}


def prepare_scope(session, args):
    population = args.get("population", "")
    questions = args.get("questions")
    bindings = args.get("datasets")
    if not isinstance(population, str) or not population.strip() or len(population) > 600:
        raise ValueError("population must describe the intended population and time range in 1..600 characters")
    if not isinstance(questions, list) or not 1 <= len(questions) <= 8 or any(not isinstance(q, str) or not q.strip() or len(q) > 600 for q in questions):
        raise ValueError("provide 1..8 concise user-question facets, not generic topic headings")
    if not isinstance(bindings, list) or not 1 <= len(bindings) <= 8:
        raise ValueError("provide 1..8 already-open dataset handles")
    planned = []
    for binding in bindings:
        handle = binding.get("path", "")
        if not isinstance(handle, str) or not handle.startswith("dataset://"):
            raise ValueError("open the table first; prepare_analysis requires dataset:// handles")
        original = session.load({"path": handle})
        where = binding.get("where", "")
        dims = binding.get("dimensions", [])
        if not isinstance(where, str) or len(where) > 2000:
            raise ValueError("where must be an explicit pandas filter or empty for the full dataset")
        if not isinstance(dims, list) or len(dims) > 6 or any(not isinstance(c, str) or c not in original.frame.columns for c in dims):
            raise ValueError("dimensions must list up to 6 existing category/time columns; do not guess labels")
        view = session.view(original, where=where.strip())
        if view.frame.empty:
            raise ValueError("scope selects zero rows; inspect category values and correct the filter")
        planned.append((original, view, where.strip(), dims))
    if len({view.handle for _, view, _, _ in planned}) != len(planned):
        raise ValueError("duplicate scoped dataset; list each resulting view once")
    declaration = "scope-" + uuid.uuid4().hex[:12]
    results, pending_scopes = [], []
    for original, view, where, dims in planned:
        scope = {"scope_id": declaration, "population": population.strip(), "questions": list(questions),
                 "where": where, "dimensions": list(dims), "source_dataset_id": original.handle,
                 "rows_before": len(original.frame), "rows_after": len(view.frame),
                 "semantic_status": "agent_declared_not_independently_verified"}
        # Scope metadata changes, not data; do not duplicate a large frame merely
        # to attach an analytical declaration. Executions snapshot this metadata.
        pending_scopes.append((view, scope))
        results.append({**view.metadata(), "analysis_scope": deepcopy(scope), "category_inventory": category_inventory(view.frame, dims),
                        "rows_excluded": len(original.frame) - len(view.frame)})
    response = {"scope_id": declaration, "population": population.strip(), "questions": questions,
                "datasets": results,
                "next_step": "Compute on these dataset_id handles. Preserve listed raw categories before pooling. Answer each planned facet; state unsupported facets explicitly."}
    if len(json.dumps(response, ensure_ascii=False, default=str).encode()) > 28000:
        # Do not discard metadata or silently present a partial scope inventory.
        raise ValueError("scope response too large; prepare fewer tables/dimensions per call")
    for view, scope in pending_scopes:
        view.analysis_scope = deepcopy(scope)
    return response


def require_scoped_inputs(session, bindings):
    if not isinstance(bindings, dict) or not bindings:
        raise ValueError("provide dataset bindings")
    scopes = []
    for name, handle in bindings.items():
        dataset = session.load({"path": handle})
        if dataset.analysis_scope is None:
            raise ValueError("Call prepare_analysis before execution; declare population, filters and question facets. Do not compute the wrong population from a raw handle.")
        scopes.append({"name": name, "dataset_id": dataset.handle, "rows": len(dataset.frame),
                       **deepcopy(dataset.analysis_scope)})
    return scopes
