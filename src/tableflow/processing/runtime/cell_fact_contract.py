"""Shared, version-bound cell facts for investigation and table inspection.

This module is deliberately a small contract layer, not a second workbook
reader.  All bytes are read by :class:`WorkbookEvidenceStore`; callers only
share the batching, identity barrier, value projection, and field projection
rules.  Keeping those rules here prevents ``facts.range`` and model-facing
inspection from silently disagreeing about a coordinate or a cached formula
value.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Iterable

from .observation_contract import normalize_observation_fields
from .workbook_contract import CONTRACT_SCHEMA_VERSION, WorkbookProtocolError
from .workbook_evidence_store import _read_workbook_identity


DEFAULT_MAX_CELLS = 512
DEFAULT_BATCH_SIZE = 32


def _fact_error(message: str, *, code: str, origin: str, actionable: bool | None,
                phase: str) -> dict[str, Any]:
    error = WorkbookProtocolError(code, message, operation="read_cell_facts",
                                  phase=phase, side_effects="none", origin=origin,
                                  model_actionable=actionable,
                                  details={"execution_repeated": False})
    # Keep the historical string for Python clients; carry the same classified
    # error to MCP instead of converting every reader failure into ValueError.
    return {"ok": False, "error": message, "error_info": error.to_dict()}


def normalize_python_value(fact: dict[str, Any]) -> None:
    """Expose a formula's saved value without confusing it with its text."""

    formula = fact.get("formula") is not None or fact.get("data_type") == "f"
    if formula:
        unavailable = fact.get("calculation_status") in {
            "formula_cache_unavailable",
            "saved_workbook_cache_error_unknown",
            "streaming_cached_error_unknown",
            "not_evaluated",
        }
        fact["value_available"] = "calculated_value" in fact and not unavailable
        fact["value"] = fact.get("calculated_value") if fact["value_available"] else None
    else:
        fact["value_available"] = "value" in fact


def normalize_cell_fact(fact: Any) -> dict[str, Any]:
    """Return one non-mutating, canonical fact record.

    Workbook readers expose slightly different raw shapes.  In particular,
    ``openpyxl`` may keep a formula expression in ``value`` while the saved
    cached result is carried separately as ``calculated_value``.  The public
    contract must not make callers know which reader produced the record, so
    every projection starts from this copied and normalized shape.  Keeping
    the copy local also prevents a range preview from changing evidence-store
    cache objects that may be reused by another query.
    """

    if not isinstance(fact, dict):
        return {}
    normalized = dict(fact)
    normalize_python_value(normalized)
    return normalized


# A sheet role can deliberately make cell values unavailable (for example,
# when a caller is inspecting a template/answer-like sheet).  Both the
# openpyxl and streaming readers must apply the same projection in that case.
# This is a *projection*, not a second permission policy: the caller already
# supplied the role and this function only removes value-bearing fields from
# the returned fact.  In particular, do not redact the ordinary readable path.
_MASKED_CELL_FACT_KEYS = frozenset(
    {
        "cell",
        "coordinate",
        "content_kind",
        "data_type",
        "style_id",
        "has_style",
        "style_detail",
        "style_detail_status",
        "style",
        "number_format",
        "formula_shape",
        "calculation_status",
        "date_system",
        "source",
    }
)


def project_cell_fact_access(
    fact: Any,
    *,
    values_accessible: bool,
) -> dict[str, Any]:
    """Apply the shared value-access projection to one cell fact.

    ``values_accessible=False`` must not merely remove a top-level ``value``:
    cached values, formula text, raw storage, display strings and formula
    metadata can all carry the same content through nested fields.  Keep only
    structural/style facts and a normalized formula shape.  The explicit
    ``value_available`` false flag is retained so callers can distinguish a
    deliberate mask from a missing reader field.
    """

    normalized = normalize_cell_fact(fact)
    if values_accessible:
        return normalized
    projected = {
        key: normalized[key]
        for key in _MASKED_CELL_FACT_KEYS
        if key in normalized
    }
    if "formula" in normalized and "formula_shape" not in projected:
        # The reader normally supplies this, but do not expose formula text if
        # a low-level caller forgot to derive the shape first.
        projected["content_kind"] = normalized.get("content_kind", "formula")
    projected["value_available"] = False
    projected["access_projection"] = "masked"
    return projected


def _storage_projection(fact: dict[str, Any], keys: tuple[str, ...]) -> dict[str, Any] | None:
    storage = fact.get("storage")
    if not isinstance(storage, dict):
        return None
    selected = {key: storage[key] for key in keys if key in storage}
    return selected or None


def project_cell_fact(fact: Any, fields: list[str]) -> dict[str, Any]:
    """Project one fact with the shared observation vocabulary."""

    normalized = normalize_cell_fact(fact)
    if not normalized:
        return {}
    projected: dict[str, Any] = {
        key: normalized[key]
        for key in ("sheet", "cell", "status", "reason", "content_kind")
        if key in normalized
    }
    selected = set(fields)
    formula = normalized.get("formula")
    date_storage = _storage_projection(normalized, ("date_system",))
    # A projected fact carries the same provenance at the top level. Preserve
    # it on repeated projection; never guess the workbook's date system.
    if date_storage is None and "date_system" in normalized:
        date_storage = {"date_system": normalized["date_system"]}
    if date_storage is not None and ("value" in selected or "calculation" in selected):
        projected["date_system"] = date_storage["date_system"]

    if "value" in selected:
        if formula is not None:
            projected["formula"] = formula
            # Python's facts bridge exposes one stable ``value`` key for both
            # constants and formulas.  For formulas it is the cached result,
            # never the expression text; the expression remains under
            # ``formula``.  Keeping this same meaning in inspect_table avoids
            # two readers teaching the model different facts.
            projected["value"] = normalized.get("value")
            projected["value_available"] = bool(normalized.get("value_available"))
            for key in ("calculated_value", "calculation_status"):
                if key in normalized:
                    projected[key] = normalized[key]
            projected["calculated_value_present"] = "calculated_value" in normalized
        else:
            for key in ("value", "value_available", "data_type"):
                if key in normalized:
                    projected[key] = normalized[key]
            storage = _storage_projection(
                normalized,
                (
                    "type", "raw_value", "raw_value_present", "raw_value_type",
                    "raw_value_exact", "typed_value", "typed_value_kind",
                ),
            )
            if storage is not None:
                projected["storage"] = storage
    if "formula" in selected:
        for key in ("formula", "formula_shape", "formula_metadata"):
            if key in normalized:
                projected[key] = normalized[key]
    if "calculation" in selected:
        for key in ("calculated_value", "calculation_status"):
            if key in normalized:
                projected[key] = normalized[key]
        projected["calculated_value_present"] = "calculated_value" in normalized
    if "format" in selected:
        for key in ("number_format", "display"):
            if key in normalized:
                projected[key] = normalized[key]
        if date_storage is not None:
            projected["date_system"] = date_storage["date_system"]
    if "style" in selected:
        for key in ("style_id", "has_style", "style", "style_detail", "style_detail_status"):
            if key in normalized:
                projected[key] = normalized[key]
    if "context" in selected:
        for key in ("merged_range", "nearest_nonempty_left", "nearest_nonempty_above", "local_context"):
            if key in normalized:
                projected[key] = normalized[key]
    if "dependencies" in selected:
        for key in ("direct_precedents", "direct_dependents", "unresolved_formula_references"):
            if key in normalized:
                projected[key] = normalized[key]
    return projected


def read_cell_facts(
    evidence_store: Any,
    source_path: str | Path,
    cells: Iterable[Any],
    *,
    context_radius: int = 0,
    include_dependencies: bool = False,
    include_reference_facts: bool = False,
    fields: list[str] | None = None,
    source_name: str | None = None,
    source_version: str | None = None,
    max_cells: int = DEFAULT_MAX_CELLS,
    batch_size: int = DEFAULT_BATCH_SIZE,
) -> dict[str, Any]:
    """Read a bounded, stable set of facts through one evidence-store path.

    The return value is the historical evidence payload with an ``ok`` wrapper
    so both Python investigations and MCP readers can use it without changing
    their public envelopes.  If the workbook is replaced while a batch is
    being read, no mixed facts are returned.
    """

    requests = list(cells)
    if not requests or len(requests) > max_cells:
        return _fact_error(f"cells must contain between 1 and {max_cells} exact cells",
                           code="invalid_request", origin="model_program", actionable=True, phase="validation")
    normalized_fields, fields_error = normalize_observation_fields(fields)
    if fields_error:
        return _fact_error(fields_error, code="invalid_request", origin="model_program", actionable=True, phase="validation")
    path = Path(source_path)
    try:
        start_identity = _read_workbook_identity(path).signature
    except Exception as exc:
        return _fact_error(f"fact query version check failed: {type(exc).__name__}",
                           code="reader_unavailable", origin="unknown", actionable=None, phase="identity")

    combined_cells: list[dict[str, Any]] = []
    combined_missing: list[dict[str, Any]] = []
    combined_invalid: list[dict[str, Any]] = []
    combined_reference: list[dict[str, Any]] = []
    reference_keys: set[tuple[str, str]] = set()
    combined_unresolved: list[dict[str, Any]] = []
    unresolved_keys: set[str] = set()
    reference_truncated = False
    reference_budget: dict[str, Any] | None = None
    readers: list[str] = []
    version_attempts = 0
    for index in range(0, len(requests), max(1, int(batch_size))):
        chunk = requests[index : index + max(1, int(batch_size))]
        try:
            chunk_facts = evidence_store.inspect_cells(
                path,
                chunk,
                context_radius=max(0, int(context_radius)),
                include_dependencies=bool(include_dependencies),
                include_reference_facts=bool(include_reference_facts),
            )
        except Exception as exc:
            # An implementation exception is positive evidence of a reader
            # defect. IO/format failures are not evidence of model fault, nor
            # enough evidence to label the filesystem/external file a bug.
            internal = isinstance(exc, (AttributeError, TypeError, NameError, AssertionError))
            return _fact_error(f"fact query failed: {type(exc).__name__}: {exc}",
                               code="reader_failure" if internal else "reader_unavailable",
                               origin="harness" if internal else "unknown",
                               actionable=False if internal else None, phase="read")
        if chunk_facts.get("version_status") not in (None, "stable"):
            return _fact_error("workbook changed during fact query; retry the exact range",
                               code="workbook_version_changed", origin="unknown", actionable=False, phase="identity")
        combined_cells.extend(item for item in chunk_facts.get("cells", []) if isinstance(item, dict))
        combined_missing.extend(item for item in chunk_facts.get("missing", []) if isinstance(item, dict))
        combined_invalid.extend(item for item in chunk_facts.get("invalid_requests", []) if isinstance(item, dict))
        if include_reference_facts:
            for item in chunk_facts.get("reference_facts", []) or []:
                if not isinstance(item, dict):
                    continue
                key = (str(item.get("sheet") or "").casefold(), str(item.get("cell") or "").upper())
                if key not in reference_keys:
                    reference_keys.add(key)
                    combined_reference.append(item)
            reference_truncated = reference_truncated or bool(chunk_facts.get("reference_facts_truncated"))
            for item in chunk_facts.get("unresolved_formula_references", []) or []:
                if not isinstance(item, dict):
                    continue
                key = str(item.get("cell") or "")
                if key not in unresolved_keys:
                    unresolved_keys.add(key)
                    combined_unresolved.append(item)
            if reference_budget is None and isinstance(chunk_facts.get("reference_fact_budget"), dict):
                reference_budget = dict(chunk_facts["reference_fact_budget"])
        if chunk_facts.get("reader"):
            readers.append(str(chunk_facts["reader"]))
        version_attempts = max(version_attempts, int(chunk_facts.get("version_check_attempts") or 0))
    try:
        end_identity = _read_workbook_identity(path).signature
    except Exception as exc:
        return _fact_error(f"fact query version check failed: {type(exc).__name__}",
                           code="reader_unavailable", origin="unknown", actionable=None, phase="identity")
    if start_identity != end_identity:
        return _fact_error("workbook changed during fact query; no mixed facts returned",
                           code="workbook_version_changed", origin="unknown", actionable=False, phase="identity")

    for fact in combined_cells:
        normalize_python_value(fact)
        if normalized_fields is not None:
            projected = project_cell_fact(fact, normalized_fields)
            fact.clear()
            fact.update(projected)
    for fact in combined_reference:
        normalize_python_value(fact)
    payload: dict[str, Any] = {
        "schema_version": "tableflow.processing.facts.v1",
        # ``path`` is the historical evidence-store response key.  Keep it
        # for inspect_table callers; the investigation facade presents the
        # same identity as its public ``source`` field below.
        "path": path.name,
        "cells": combined_cells,
        "missing": combined_missing,
        "invalid_requests": combined_invalid,
        "cell_fact_schema_version": CONTRACT_SCHEMA_VERSION,
        "reader": readers[0] if len(set(readers)) == 1 and readers else "mixed",
        "context_radius": max(0, int(context_radius)),
        "query_chunks": (len(requests) + max(1, int(batch_size)) - 1) // max(1, int(batch_size)),
        "version_status": "stable",
        "version_check_attempts": version_attempts,
    }
    if source_name is not None:
        payload["source"] = source_name
    if source_version is not None:
        payload["source_version"] = source_version
    if include_reference_facts:
        payload.update({
            "reference_facts": combined_reference,
            "reference_facts_truncated": reference_truncated,
            "unresolved_formula_references": combined_unresolved,
            "reference_fact_budget": reference_budget or {},
        })
    return {"ok": True, "facts": payload}
