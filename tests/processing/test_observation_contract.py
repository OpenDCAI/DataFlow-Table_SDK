"""Offline tests for the WBC observation projection and execute-time reads."""

from __future__ import annotations

import asyncio
import json
import pytest
from pathlib import Path

from mcp.types import CallToolRequestParams, PaginatedRequestParams
from openpyxl import Workbook
from openpyxl.chart import LineChart, Reference

from tableflow.processing.runtime.workbook_evidence_store import WorkbookEvidenceStore
from tableflow.processing.tools.processing_tools import (
    _normalize_observe_requests,
    _normalize_observation_fields,
    _project_cell_fact,
    _project_cell_observation_payload,
    _project_range_preview,
    _public_calculation_fact,
    _compact_observe_results,
    _fit_candidate_receipt,
    _decode_reader_response,
    _payload_coordinate_complete,
    _payload_fields_complete,
    _payload_read_complete,
    build_processing_mcp_server,
)
from tableflow.processing.tools.observation_transport import ObservationTransport
from tableflow.processing.runtime.observation_contract import normalize_observe_requests
from tableflow.processing.runtime.workbook_operations import WorkbookOperations
from tableflow.processing.tools.tool_surface import query_arguments


@pytest.mark.parametrize('date_system', ['1900', '1904'])
@pytest.mark.parametrize('fields', [['value'], ['format'], ['value', 'format']])
def test_repeated_projection_preserves_date_system(date_system, fields):
    raw = {'sheet': 'Model', 'cell': 'A1', 'value': 45000,
           'storage': {'date_system': date_system}, 'number_format': 'yyyy-mm-dd'}
    first = _project_cell_fact(raw, fields)
    assert first['date_system'] == date_system
    assert _project_cell_fact(first, fields) == first
    assert raw['storage'] == {'date_system': date_system}


def test_saved_chart_observation_exposes_appearance_without_growing_directory(tmp_path):
    path = tmp_path / 'chart.xlsx'
    book = Workbook()
    sheet = book.active
    sheet.title = 'Model'
    for row in [('X', 'Y'), (1, 2), (2, 3)]:
        sheet.append(row)
    chart = LineChart()
    chart.add_data(Reference(sheet, min_col=2, min_row=1, max_row=3), titles_from_data=True)
    chart.title = 'Revenue'
    chart.y_axis.title = 'Amount'
    chart.legend.position = 'b'
    chart.series[0].marker.symbol = 'circle'
    sheet.add_chart(chart, 'D1')
    book.save(path)
    book.close()
    store = WorkbookEvidenceStore()
    query = store.inspect_objects(path, kind='chart', sheet='Model')
    assert query['status'] == 'observed'
    obj = query['objects'][0]
    assert obj['native_name']
    assert obj['name'] == obj['native_name']
    assert obj['id'] == f"Model!chart:{obj['native_name']}"
    assert obj['legacy_name'] == 'chart_1'
    assert obj['title'] == 'Revenue'
    assert obj['legend'] is True and obj['legend_position'] == 'bottom'
    assert obj['y_axis']['title'] == 'Amount'
    assert obj['series'][0]['markers'] == 'circle'
    directory = store.inspect_objects(path, kind='directory', include_state=True)
    obj = next(o for o in directory['objects'] if o['kind'] == 'chart')
    assert 'legend' not in obj  # new details are opt-in, not a larger default receipt
    assert 'markers' not in obj['series'][0]
    projected = store.inspect_objects(path, kind='chart', fields=['legend', 'legend_position'])
    assert projected['objects'][0]['legend_position'] == 'bottom'
    assert 'series' not in projected['objects'][0]


@pytest.mark.parametrize("address", ["A", "1", "A0", "A1048577", "XFE1", "A1:B0"])
def test_observation_rejects_unbounded_or_out_of_bounds_a1(address):
    requests, error = normalize_observe_requests([{
        "kind": "cells", "sheet": "Model", "cells": [address], "fields": ["value"]
    }])
    assert error is None
    assert requests[0]["status"] == "invalid_request"


def test_observation_keeps_requested_unavailable_fields_explicit():
    snapshot = {"object_kind": "chart", "legend": True, "read_status": "complete"}
    WorkbookOperations._apply_requested_field_status(
        snapshot, ["legend", "legend_position", "not_a_real_field"]
    )
    assert snapshot["fields_unavailable"] == ["legend_position", "not_a_real_field"]
    assert snapshot["read_complete"] is False


def test_requested_facts_precede_large_default_advisories():
    cells = [{"cell": f"A{i}", "formula": "=SUM(B1:B10)", "calculated_value": i}
             for i in range(1, 21)]
    receipt = {
        "candidate_id": "candidate_1", "evidence_status": "verified",
        "execution": {"ok": True}, "factual_blockers": [],
        "artifacts": [{"name": "output.xlsx", "readable": True}],
        "declared_contract_delta": {"status": "mismatch", "observed_change_count": 100,
                                    "mismatches": [{"message": "style-only " * 100}] * 8},
        "observations": [{"request_index": 0, "kind": "cells", "status": "complete",
                          "candidate_id": "candidate_1", "sheet": "Model", "cells": cells}],
    }
    packed = _fit_candidate_receipt(receipt)
    assert packed["observations"][0]["cells"] == cells
    assert packed["observations"][0]["receipt_complete"] is True
    assert packed["declared_contract_delta"]["status"] == "mismatch"
    assert len(json.dumps(packed, ensure_ascii=False).encode("utf-8")) <= 12000 + len(json.dumps(packed["observations"]).encode())


def test_unequal_observations_that_fit_are_not_given_equal_quotas():
    cells = [
        {"cell": f"A{i}", "formula": "=SUM(B1:B10)", "calculated_value": i,
         "calculation_status": "saved_workbook_cache", "number_format": "0.00%"}
        for i in range(1, 16)
    ]
    observations = [
        {"request_index": index, "kind": "cells", "status": "complete",
         "candidate_id": "candidate_2", "sheet": sheet, "cells": facts}
        for index, (sheet, facts) in enumerate([
            ("Model", cells), ("Inputs", [{"cell": "A1", "value": False}]),
            ("Output", [{"cell": "B1", "value": 0}]),
        ])
    ]
    receipt = {
        "candidate_id": "candidate_2", "evidence_status": "verified",
        "execution": {"ok": True}, "factual_blockers": [],
        "artifacts": [{"name": "output.xlsx", "readable": True}],
        "declared_contract_delta": {"status": "mismatch", "detail": "x" * 3000},
        "observations": observations,
    }
    assert len(json.dumps(receipt, ensure_ascii=False).encode("utf-8")) < 7200
    packed = _fit_candidate_receipt(receipt)
    assert [item["cells"] for item in packed["observations"]] == [
        cells, [{"cell": "A1", "value": False}], [{"cell": "B1", "value": 0}],
    ]
    assert all(item["receipt_complete"] for item in packed["observations"])
    assert len(json.dumps(packed, ensure_ascii=False).encode("utf-8")) <= 12000 + len(json.dumps(packed["observations"]).encode())


def test_oversized_receipt_keeps_requests_before_optional_summaries():
    cells = [{"cell": f"A{i}", "value": i, "formula": "=B1+C1"} for i in range(15)]
    receipt = {
        "candidate_id": "candidate_3", "execution": {"ok": False},
        "factual_blockers": [{"code": "new_formula_cycle", "cell": "A1"}],
        "declared_contract_delta": {"status": "mismatch", "detail": "x" * 10000},
        "observations": [
            {"request_index": 0, "kind": "cells", "status": "complete",
             "candidate_id": "candidate_3", "cells": cells},
            {"request_index": 1, "kind": "cells", "status": "complete",
             "candidate_id": "candidate_3", "cells": [{"cell": "Z1", "value": None}]},
        ],
    }
    packed = _fit_candidate_receipt(receipt)
    assert packed["observations"][0]["cells"] == cells
    assert packed["observations"][1]["cells"] == [{"cell": "Z1", "value": None}]
    assert packed["factual_blockers"] == receipt["factual_blockers"]
    assert packed["candidate_id"] == "candidate_3"
    assert len(json.dumps(packed, ensure_ascii=False).encode("utf-8")) <= 12000 + len(json.dumps(packed["observations"]).encode())


def _make_book(path: Path) -> Path:
    book = Workbook()
    sheet = book.active
    sheet.title = "Model"
    sheet["A1"] = 7
    sheet["B1"] = "=A1*2"
    sheet["C1"] = False
    sheet["D1"] = ""
    sheet["E1"].number_format = "0.0%"
    book.save(path)
    book.close()
    return path


def _tool_json(result) -> dict:
    text = result.content[0].text
    return json.loads(text)


def test_calculation_projection_preserves_false_zero_empty_and_long_formula():
    formula = "=" + ("A1+" * 80) + "1"
    assert _public_calculation_fact(
        {
            "cell": "Model!B1",
            "formula": formula,
            "calculated_value": 0,
            "calculation_status": "saved_workbook_cache",
        }
    ) == {
        "cell": "Model!B1",
        "formula": formula,
        "calculated_value": 0,
        "calculation_status": "saved_workbook_cache",
        "calculated_value_present": True,
    }
    assert _public_calculation_fact(
        {"cell": "Model!C1", "calculated_value": False}
    )["calculated_value"] is False
    assert _public_calculation_fact(
        {"cell": "Model!D1", "calculated_value": ""}
    )["calculated_value"] == ""
    assert _public_calculation_fact({"cell": "Model!E1"}) == {
        "cell": "Model!E1",
        "calculation_status": "unknown",
        "calculated_value_present": False,
    }


def test_explicit_cell_fields_are_lossless_for_requested_groups_only(tmp_path):
    fixture_path = tmp_path / "fields_fixture.xlsx"
    source = WorkbookEvidenceStore().inspect_cells(
        _make_book(fixture_path),
        ["Model!B1"],
        context_radius=1,
        include_dependencies=False,
    )
    projected = _project_cell_observation_payload(source, ["formula", "calculation"])
    fact = projected["cells"][0]
    assert fact["formula"] == "=A1*2"
    assert fact["calculation_status"] == "formula_cache_unavailable"
    assert fact["calculated_value_present"] is False
    assert "local_context" not in fact
    assert "number_format" not in fact
    assert projected["observation_fields"] == ["formula", "calculation"]


def test_fields_union_legacy_flags_and_invalid_fields_are_deterministic():
    fields, error = _normalize_observation_fields(["formula", "formula"])
    assert error is None
    assert fields == ["formula"]
    fields, error = _normalize_observation_fields([])
    assert fields is None
    assert "at least one" in error
    requests, error = _normalize_observe_requests(
        [
            {"kind": "cells", "sheet": "Model", "cells": ["$b$1"]},
            {"kind": "cells", "sheet": "Model", "cells": ["A1:B2"]},
            {"kind": "objects", "object_kind": "chart", "fields": ["title_present"]},
        ]
    )
    assert error is None
    assert requests[0]["cells"] == ["B1"]
    assert requests[0]["fields"] == ["value", "formula", "calculation", "format"]
    assert requests[1]["status"] == "invalid_request"
    assert requests[2]["fields"] == ["title_present"]
    cross_kind, error = _normalize_observe_requests(
        [{"kind": "objects", "object_kind": "chart", "cells": ["A1"]}]
    )
    assert error is None
    assert cross_kind[0]["status"] == "invalid_request"


def test_observe_accepts_twenty_cells_and_chunks_the_internal_read():
    cells = [f"A{index}" for index in range(1, 21)]
    requests, error = _normalize_observe_requests(
        [{"kind": "cells", "sheet": "Model", "cells": cells}]
    )
    assert error is None
    assert requests[0]["cells"] == cells
    rejected, error = _normalize_observe_requests(
        [{"kind": "cells", "sheet": "Model", "cells": cells + ["A21"]}]
    )
    assert error is None
    assert rejected[0]["status"] == "invalid_request"
    assert "between 1 and 20" in rejected[0]["reason"]


def test_shared_query_arguments_preserve_cell_and_range_options():
    _, cell_calls = query_arguments(
        {
            "kind": "cells",
            "sheet": "Model",
            "cells": ["A1"],
            "context_radius": 2,
            "include_dependencies": True,
            "include_reference_facts": True,
            "fields": ["value"],
        },
        {},
    )
    assert cell_calls == [{
        "cells": [{"sheet": "Model", "cell": "A1"}],
        "context_radius": 2,
        "include_dependencies": True,
        "include_reference_facts": True,
        "fields": ["value"],
    }]
    _, range_calls = query_arguments(
        {
            "kind": "ranges",
            "sheet": "Model",
            "ranges": ["A1:B2"],
            "fields": ["formula"],
            "include_cell_facts": False,
        },
        {},
    )
    assert range_calls == [{
        "ranges": [{
            "sheet": "Model",
            "range": "A1:B2",
            "fields": ["formula"],
            "include_cell_facts": False,
        }],
    }]


def test_nested_observation_conflict_is_reported_without_dropping_siblings():
    requests, error = normalize_observe_requests([{
        "kind": "ranges",
        "ranges": [
            {"sheet": "Model", "range": "A1:B2"},
            {"sheet": "Other", "range": "C1:D2"},
        ],
        "sheet": "Model",
    }])
    assert error is None
    assert len(requests) == 2
    assert requests[0]["status"] == "pending"
    assert requests[1]["status"] == "invalid_request"
    assert "ranges[1]" in requests[1]["reason"]
    assert "conflicts" in requests[1]["reason"]


def test_reader_error_envelope_is_not_reparsed_as_json_error():
    status, payload = _decode_reader_response({
        "isError": True,
        "content": [{"type": "text", "text": "ERROR: missing sheet"}],
    })
    assert status == "error"
    assert payload["error"]["message"] == "ERROR: missing sheet"
    assert _payload_read_complete(payload) is False
    status, payload = _decode_reader_response({
        "content": [{"type": "text", "text": "ERROR: legacy reader failure"}],
    })
    assert status == "error"
    assert payload["error"]["message"] == "ERROR: legacy reader failure"
    status, payload = _decode_reader_response({
        "isError": True,
        "structuredContent": {
            "schema_version": "tableflow.processing.error.v1",
            "error": {
                "code": "invalid_fields",
                "message": "unsupported field",
                "details": {"parameter": "fields"},
            },
        },
        "content": [{"type": "text", "text": "ERROR: unsupported field"}],
    })
    assert status == "error"
    assert payload["error"]["code"] == "invalid_fields"
    assert payload["error"]["details"]["parameter"] == "fields"


def test_normal_reader_non_json_is_protocol_fault_and_truncation_is_incomplete():
    with pytest.raises(ValueError, match="non-JSON"):
        _decode_reader_response({
            "content": [{"type": "text", "text": "not a JSON payload"}],
        })
    assert _payload_read_complete({"status": "returned", "truncated": True}) is False
    assert _payload_read_complete({
        "status": "returned",
        "ranges": [{"range_complete": False}],
    }) is False


def test_field_delivery_is_separate_from_coordinate_delivery():
    payload = {
        "status": "returned",
        "range_complete": True,
        "fields_unavailable": {
            "requested": ["dependencies"],
            "unsupported": ["dependencies"],
        },
    }
    assert _payload_coordinate_complete(payload) is True
    assert _payload_fields_complete(payload) is False
    assert _payload_read_complete(payload) is False


@pytest.mark.parametrize(
    ("payload", "coordinates", "fields"),
    [
        (
            {
                "status": "partial",
                "range_complete": True,
                "fields_unavailable": ["dependencies"],
            },
            True,
            False,
        ),
        (
            {
                "status": "partial",
                "ranges": [{"range_complete": False}],
            },
            False,
            True,
        ),
        (
            {
                "status": "partial",
                "objects": [{"series_truncated": True}],
            },
            True,
            False,
        ),
        (
            {"read_complete": False},
            False,
            True,
        ),
        (
            {
                "status": "observed",
                "objects": [{"field_status": {"series": "observed"}}],
            },
            True,
            True,
        ),
    ],
)
def test_completeness_does_not_overclaim_ambiguous_or_paginated_payloads(
    payload, coordinates, fields
):
    assert _payload_coordinate_complete(payload) is coordinates
    assert _payload_fields_complete(payload) is fields
    assert _payload_read_complete(payload) is (coordinates and fields)


def test_range_projection_keeps_matrix_and_reports_missing_facts():
    preview = {"preview": [[1]], "cell_facts": [{"cell": "A1", "value": 1}]}
    _project_range_preview(preview, ["value"])
    assert preview["cell_facts"] == [{"cell": "A1", "value": 1, "value_available": True}]
    assert preview["observation_fields"] == ["value"]
    no_facts = {"preview": [[1]]}
    _project_range_preview(no_facts, ["formula"])
    assert no_facts["fields_unavailable"]["reason"]


def test_range_formula_projection_uses_same_cached_value_semantics_as_cells():
    raw_fact = {
        "sheet": "Model",
        "cell": "B1",
        "formula": "=A1*2",
        # This is the raw reader shape that used to leak the expression as the
        # public value while also carrying a saved result separately.
        "value": "=A1*2",
        "calculated_value": 14,
        "calculation_status": "saved_workbook_cache",
    }
    preview = {"preview": [["=A1*2"]], "cell_facts": [raw_fact]}
    _project_range_preview(preview, ["value", "formula", "calculation"])
    fact = preview["cell_facts"][0]
    assert fact["formula"] == "=A1*2"
    assert fact["value"] == 14
    assert fact["value_available"] is True
    assert fact["calculated_value"] == 14
    # Projection is non-destructive to the raw record held by the caller.
    assert raw_fact["value"] == "=A1*2"


def test_range_default_cell_facts_are_normalized_without_changing_matrix():
    preview = {
        "preview": [["=A1*2"]],
        "cell_facts": [{
            "cell": "B1",
            "formula": "=A1*2",
            "value": "=A1*2",
            "calculated_value": 14,
            "calculation_status": "saved_workbook_cache",
        }],
    }
    _project_range_preview(preview, None)
    assert preview["preview"] == [["=A1*2"]]
    assert preview["cell_facts"][0]["value"] == 14
    assert preview["cell_facts"][0]["value_available"] is True
    assert preview["cell_facts_semantics"] == "normalized_cell_facts_v1"


def test_inspection_aggregate_marks_unsupported_requested_fields_partial(tmp_path):
    path = tmp_path / "field_status.xlsx"
    _make_book(path)
    server = build_processing_mcp_server(tmp_path, tool_surface="unified")
    reply = asyncio.run(
        server["instance"]._request_handlers["tools/call"].handler(
            None,
            CallToolRequestParams(
                name="inspect_table",
                arguments={
                    "path": path.name,
                    "requests": [{
                        "kind": "ranges",
                        "sheet": "Model",
                        "ranges": ["A1:B1"],
                        "fields": ["dependencies"],
                    }],
                },
            ),
        )
    )
    payload = json.loads(reply.content[0].text)
    observation = payload["observations"][0]
    assert observation["coordinate_read_complete"] is True
    assert observation["fields_complete"] is False
    assert observation["read_complete"] is False
    assert observation["status"] == "partial"


def test_default_projection_deduplicates_nested_copies_without_dropping_zero():
    fact = {
        "sheet": "Model",
        "cell": "B1",
        "value": "=A1*2",
        "formula": "=A1*2",
        "calculated_value": 0,
        "calculation_status": "saved_workbook_cache",
        "number_format": "General",
        "storage": {
            "raw_value": "=A1*2",
            "formula": "=A1*2",
            "calculated_value": 0,
            "calculation_status": "saved_workbook_cache",
            "raw_value_type": "str",
        },
        "display": {"number_format": "General", "hint": "general"},
    }
    projected = _project_cell_observation_payload({"cells": [fact]}, None)
    compact = projected["cells"][0]
    assert compact["formula"] == "=A1*2"
    assert compact["calculated_value"] == 0
    assert "raw_value" not in compact["storage"]
    assert "formula" not in compact["storage"]
    assert "calculated_value" not in compact["storage"]
    assert "calculation_status" not in compact["storage"]
    assert "number_format" not in compact["display"]
    assert "deduplicated_fields" not in compact
    assert projected["observation_encoding"] == "lossless_deduplicated_v2"


@pytest.mark.parametrize(
    ("top_level", "nested"),
    [
        (False, 0),
        (0, False),
        (1, 1.0),
        (0.0, -0.0),
    ],
)
def test_default_projection_never_deduplicates_different_json_types(top_level, nested):
    fact = {
        "cell": "A1",
        "value": top_level,
        "storage": {"raw_value": nested, "raw_value_type": type(nested).__name__},
    }
    projected = _project_cell_observation_payload({"cells": [fact]}, None)
    assert projected["cells"][0]["storage"]["raw_value"] == nested


def test_default_projection_does_not_grow_a_small_response_for_marker_text():
    fact = {
        "cell": "A1",
        "value": 1,
        "storage": {"raw_value": 1},
    }
    original = {"cells": [fact]}
    projected = _project_cell_observation_payload(original, None)
    assert len(json.dumps(projected, ensure_ascii=False).encode("utf-8")) <= len(
        json.dumps(original, ensure_ascii=False).encode("utf-8")
    )


def test_value_projection_keeps_date_system_without_inferring_date():
    fact = {
        "sheet": "Model",
        "cell": "A1",
        "value": 42263.0,
        "storage": {"raw_value": 42263.0, "date_system": 1904},
    }
    value_only = _project_cell_fact(fact, ["value"])
    calculation_only = _project_cell_fact(
        {**fact, "formula": "=B1", "calculated_value": 42263.0},
        ["calculation"],
    )
    assert value_only["date_system"] == 1904
    assert calculation_only["date_system"] == 1904
    assert value_only["value"] == 42263.0


def test_unified_reader_large_response_has_one_paging_snapshot(tmp_path, monkeypatch):
    path = tmp_path / "input.xlsx"
    book = Workbook()
    sheet = book.active
    sheet.title = "Model"
    for row in range(1, 121):
        sheet.append([f"value-{row}-{column}-{'x' * 18}" for column in range(1, 21)])
    book.save(path)
    book.close()

    published: list[object] = []
    original_publish = ObservationTransport.publish

    def counted_publish(self, payload):
        published.append(payload)
        return original_publish(self, payload)

    monkeypatch.setattr(ObservationTransport, "publish", counted_publish)
    server = build_processing_mcp_server(tmp_path, tool_surface="unified")
    reply = asyncio.run(
        server["instance"]._request_handlers["tools/call"].handler(
            None,
            CallToolRequestParams(
                name="inspect_table",
                arguments={
                    "path": "input.xlsx",
                    "requests": [{
                        "kind": "sheet",
                        "sheet": "Model",
                        "rows": 120,
                        "cols": 20,
                        "include_cell_facts": True,
                    }],
                },
            ),
        )
    )
    first_page = json.loads(reply.content[0].text)
    assert len(published) == 1
    assert first_page["observation_id"] == "obs_1"
    pages = [first_page]
    while not pages[-1].get("delivery_complete", True):
        continuation = pages[-1]["continuation"]["arguments"]
        next_reply = asyncio.run(
            server["instance"]._request_handlers["tools/call"].handler(
                None,
                CallToolRequestParams(
                    name="read_observation",
                    arguments=continuation,
                ),
            )
        )
        page = json.loads(next_reply.content[0].text)
        assert page["observation_id"] == first_page["observation_id"]
        pages.append(page)
    records = [record for page in pages for record in page.get("records", [])]
    assert len(records) > 1
    # Array slices legitimately share a pointer; their spans must not overlap
    # or repeat. Verify exact cell coverage as well as transport identities.
    identities = [(
        record["pointer"], record.get("slice", {}).get("start"),
        record.get("slice", {}).get("end"), record.get("character_offset"),
    ) for record in records]
    assert len(set(identities)) == len(records)
    facts = [fact for record in records
             if record["pointer"].endswith("/cell_facts")
             for fact in record["value"]]
    from openpyxl.utils import get_column_letter
    expected = {f"{get_column_letter(column)}{row}": f"value-{row}-{column}-{'x' * 18}"
                for row in range(1, 121) for column in range(1, 21)}
    assert len(facts) == len(expected)
    assert {fact["cell"]: fact["value"] for fact in facts} == expected


def test_observation_receipt_compaction_omits_whole_range_fields_not_fragments():
    huge_range = {
        "sheet": "Model",
        "requested_range": "A1:Z100",
        "returned_range": "A1:Z100",
        "range_complete": True,
        "preview": [["x" for _ in range(26)] for _ in range(100)],
        "cell_facts": [{"cell": f"A{row}", "formula": "=" + "A1+" * 100 + "1"} for row in range(1, 100)],
    }
    compact = _compact_observe_results(
        [{
            "request_index": 0,
            "kind": "ranges",
            "status": "complete",
            "candidate_id": "candidate_1",
            "artifact_name": "output.xlsx",
            "sheet": "Model",
            "observation_fields": ["formula"],
            "ranges": [huge_range],
            "_continuation_request": {
                "tool": "inspect_ranges",
                "arguments": {
                    "candidate_id": "candidate_1",
                    "artifact_name": "output.xlsx",
                    "ranges": [{"sheet": "Model", "range": "A1:Z100", "fields": ["formula"]}],
                },
            },
        }],
        max_bytes=1600,
    )
    encoded = json.dumps(compact, ensure_ascii=False).encode("utf-8")
    assert len(encoded) <= 1600
    assert compact[0]["receipt_observation_truncated"] is True
    assert compact[0]["continuation"]["tool"] == "inspect_ranges"
    assert compact[0]["continuation"]["arguments"]["candidate_id"] == "candidate_1"


def test_observation_packing_keeps_request_order_and_separates_read_from_receipt():
    items = [
        {
            "request_index": 0,
            "request_source": "observe",
            "kind": "cells",
            "status": "complete",
            "candidate_id": "candidate_7",
            "artifact_name": "output.xlsx",
            "sheet": "Model",
            "cells": [{"cell": "A1", "value": 1}],
            "_continuation_request": {
                "tool": "inspect_workbook_cells",
                "arguments": {"candidate_id": "candidate_7", "cells": ["A1"]},
            },
        },
        {
            "request_index": 1,
            "request_source": "observe",
            "kind": "objects",
            "status": "partial",
            "candidate_id": "candidate_7",
            "artifact_name": "output.xlsx",
            "object_kind": "chart",
            "reason": "object details are paginated",
            "objects": [{"object_id": "chart_1", "title": "Revenue"}],
            "_continuation_request": {
                "tool": "inspect_workbook_objects",
                "arguments": {"candidate_id": "candidate_7", "kind": "chart"},
            },
        },
    ]
    packed = _compact_observe_results(items, max_bytes=2400)
    assert [item["request_index"] for item in packed] == [0, 1]
    assert packed[0]["read_complete"] is True
    assert packed[0]["receipt_complete"] is True
    assert packed[1]["read_complete"] is False
    assert packed[1]["receipt_complete"] is True
    assert all(item["candidate_id"] == "candidate_7" for item in packed)


class _FakeCandidateSession:
    excel_recalculation_mode = "off"

    def __init__(self, output: Path):
        self.output = output
        self.execute_count = 0

    def configure_write_targets(self, _targets):
        return None

    def configure_formula_error_targets(self, _targets):
        return None

    def execute(self, _script, *, base_candidate_id=None, revision_reason=""):
        self.execute_count += 1
        return {
            "accepted": True,
            "candidate_id": "candidate_1",
            "evidence_status": "verified",
            "probe_dir": str(self.output.parent),
            "execution": {"ok": True, "returncode": 0, "stdout_tail": "", "stderr_tail": ""},
            "artifacts": [
                {
                    "kind": "workbook",
                    "name": self.output.name,
                    "readable": True,
                    "size_bytes": self.output.stat().st_size,
                    "workbook_diff": {},
                    "workbook_operations": {},
                }
            ],
            "factual_blockers": [],
            "infrastructure_issues": [],
        }

    def resolve_candidate_artifact(self, candidate_id, artifact_name):
        assert candidate_id == "candidate_1"
        assert artifact_name == self.output.name
        return self.output, ""

    def record_sheet_inspection(self, **_kwargs):
        return None


class _WatchFakeCandidateSession(_FakeCandidateSession):
    def __init__(self, output: Path, source: Path):
        super().__init__(output)
        self.source = source

    def resolve_candidate_artifact(self, candidate_id, artifact_name):
        assert artifact_name == self.output.name
        if candidate_id == "base_1":
            return self.source, ""
        return super().resolve_candidate_artifact(candidate_id, artifact_name)


@pytest.mark.parametrize('observe', [
    'invalid envelope',
    [{'kind': 'ranges', 'sheet': 'Other', 'ranges': [{'sheet': 'Model', 'range': 'A1:B2'}]}],
    [{'kind': 'cells', 'sheet': 'Model', 'cells': [12]}],
    [{'kind': 'unknown'}],
    [{'kind': 'cells', 'sheet': 'Model', 'cells': ['A1']}] * 9,
])
def test_real_mcp_bad_optional_observation_does_not_discard_script(tmp_path, observe):
    _make_book(tmp_path / 'input.xlsx')
    session = _FakeCandidateSession(_make_book(tmp_path / 'output.xlsx'))
    server = build_processing_mcp_server(tmp_path, candidate_probe_session=session)
    call = server['instance']._request_handlers['tools/call'].handler
    result = asyncio.run(call(None, CallToolRequestParams(
        name='execute_candidate', arguments={'script': "print('synthetic')", 'observe': observe})))
    assert session.execute_count == 1
    receipt = _tool_json(result)
    assert receipt['candidate_id'] == 'candidate_1'
    assert any(item['status'] == 'invalid_request' for item in receipt['observations'])


def test_real_mcp_invalid_script_is_still_rejected_before_execution(tmp_path):
    session = _FakeCandidateSession(_make_book(tmp_path / 'output.xlsx'))
    server = build_processing_mcp_server(tmp_path, candidate_probe_session=session)
    call = server['instance']._request_handlers['tools/call'].handler
    result = asyncio.run(call(None, CallToolRequestParams(
        name='execute_candidate', arguments={'script': ['invalid'], 'observe': []})))
    assert session.execute_count == 0
    assert 'Input validation error' in result.content[0].text


def test_real_mcp_entry_exposes_fields_and_observe_and_reads_candidate_once(tmp_path):
    input_path = _make_book(tmp_path / "input.xlsx")
    output_path = _make_book(tmp_path / "output.xlsx")
    fake_session = _FakeCandidateSession(output_path)
    server = build_processing_mcp_server(
        tmp_path,
        candidate_probe_session=fake_session,
    )
    instance = server["instance"]
    list_handler = instance._request_handlers["tools/list"].handler
    listed = asyncio.run(list_handler(None, PaginatedRequestParams()))
    by_name = {item.name: item for item in listed.tools}
    assert "observe" in by_name["execute_candidate"].input_schema["properties"]
    assert "fields" in by_name["inspect_workbook_cells"].input_schema["properties"]

    call_handler = instance._request_handlers["tools/call"].handler
    inspected = asyncio.run(
        call_handler(
            None,
            CallToolRequestParams(
                name="inspect_workbook_cells",
                arguments={"path": input_path.name, "cells": [{"sheet": "Model", "cell": "B1"}], "fields": ["formula", "calculation"]},
            ),
        )
    )
    inspected_payload = _tool_json(inspected)
    assert inspected_payload["cells"][0]["formula"] == "=A1*2"
    assert "local_context" not in inspected_payload["cells"][0]

    legacy_default = asyncio.run(
        call_handler(
            None,
            CallToolRequestParams(
                name="inspect_workbook_cells",
                arguments={"path": input_path.name, "cells": [{"sheet": "Model", "cell": "B1"}]},
            ),
        )
    )
    legacy_payload = _tool_json(legacy_default)
    assert "local_context" in legacy_payload["cells"][0]

    explicit_with_legacy_flag = asyncio.run(
        call_handler(
            None,
            CallToolRequestParams(
                name="inspect_workbook_cells",
                arguments={
                    "path": input_path.name,
                    "cells": [{"sheet": "Model", "cell": "B1"}],
                    "fields": ["formula"],
                    "include_dependencies": True,
                },
            ),
        )
    )
    explicit_payload = _tool_json(explicit_with_legacy_flag)
    assert "direct_precedents" in explicit_payload["cells"][0]
    assert "dependencies" in explicit_payload["observation_fields"]

    ranged = asyncio.run(
        call_handler(
            None,
            CallToolRequestParams(
                name="inspect_ranges",
                arguments={
                    "path": input_path.name,
                    "ranges": [{"sheet": "Model", "range": "A1:B1", "fields": ["formula", "calculation"]}],
                },
            ),
        )
    )
    ranged_payload = _tool_json(ranged)
    assert ranged_payload["ranges"][0]["observation_fields"] == ["formula", "calculation"]
    assert {fact["cell"] for fact in ranged_payload["ranges"][0]["cell_facts"]} >= {"A1", "B1"}

    executed = asyncio.run(
        call_handler(
            None,
            CallToolRequestParams(
                name="execute_candidate",
                arguments={
                    "script": "print('synthetic')",
                    "observe": [
                        {"kind": "cells", "sheet": "Model", "cells": ["B1"], "fields": ["formula", "calculation"]},
                        {"kind": "objects", "object_kind": "chart", "sheet": "Model"},
                    ],
                },
            ),
        )
    )
    receipt = _tool_json(executed)
    assert receipt["accepted"] is True
    assert receipt["observation_schema_version"] == "tableflow.processing.observation.v1"
    assert [item["status"] for item in receipt["observations"]] == ["complete", "unavailable"]
    assert receipt["observations"][0]["cells"][0]["formula"] == "=A1*2"
    assert receipt["observations"][0]["cells"][0]["calculated_value_present"] is False
    assert fake_session.execute_count == 1


def test_cells_ranges_candidate_observe_and_python_facts_share_formula_value_semantics(tmp_path):
    input_path = _make_book(tmp_path / "input.xlsx")
    output_path = _make_book(tmp_path / "output.xlsx")
    fake_session = _FakeCandidateSession(output_path)
    server = build_processing_mcp_server(
        tmp_path,
        candidate_probe_session=fake_session,
    )
    call_handler = server["instance"]._request_handlers["tools/call"].handler
    fields = ["value", "formula", "calculation"]

    cell_reply = asyncio.run(
        call_handler(
            None,
            CallToolRequestParams(
                name="inspect_workbook_cells",
                arguments={
                    "path": input_path.name,
                    "cells": [{"sheet": "Model", "cell": "B1"}],
                    "fields": fields,
                },
            ),
        )
    )
    range_reply = asyncio.run(
        call_handler(
            None,
            CallToolRequestParams(
                name="inspect_ranges",
                arguments={
                    "path": input_path.name,
                    "ranges": [{"sheet": "Model", "range": "B1", "fields": fields}],
                },
            ),
        )
    )
    cell_fact = _tool_json(cell_reply)["cells"][0]
    range_fact = _tool_json(range_reply)["ranges"][0]["cell_facts"][0]

    execute_reply = asyncio.run(
        call_handler(
            None,
            CallToolRequestParams(
                name="execute_candidate",
                arguments={
                    "script": "print('synthetic')",
                    "observe": [
                        {"kind": "cells", "sheet": "Model", "cells": ["B1"], "fields": fields},
                        {"kind": "ranges", "sheet": "Model", "ranges": ["B1"], "fields": fields},
                    ],
                },
            ),
        )
    )
    observations = _tool_json(execute_reply)["observations"]
    candidate_cell = observations[0]["cells"][0]
    candidate_range = observations[1]["ranges"][0]["cell_facts"][0]

    from tableflow.processing.runtime.investigation import InvestigationSession

    python_result = InvestigationSession(
        tmp_path,
        private_root=tmp_path / ".private",
    ).run(
        code=(
            "from tableflow_investigation import facts; import json; "
            "x=facts.range(file='input.xlsx', sheet='Model', a1='B1', "
            "fields=['value','formula','calculation']); "
            "print(json.dumps(x['cells'][0], ensure_ascii=False))"
        ),
        timeout_seconds=20,
    )
    assert python_result["ok"] is True
    python_fact = json.loads(python_result["receipt"]["stdout"].strip())

    def signature(fact):
        return (
            fact.get("formula"),
            fact.get("value"),
            fact.get("value_available"),
            fact.get("calculated_value_present"),
        )

    assert signature(cell_fact) == signature(range_fact)
    assert signature(cell_fact) == signature(candidate_cell)
    assert signature(cell_fact) == signature(candidate_range)
    assert signature(cell_fact) == signature(python_fact)


def test_watch_and_observe_share_one_after_read(monkeypatch, tmp_path):
    input_path = _make_book(tmp_path / "input.xlsx")
    output_path = _make_book(tmp_path / "output.xlsx")
    fake_session = _WatchFakeCandidateSession(output_path, input_path)
    calls = []
    original = WorkbookEvidenceStore.inspect_cells

    def spy(self, path, cells, **kwargs):
        calls.append(Path(path).name)
        return original(self, path, cells, **kwargs)

    monkeypatch.setattr(WorkbookEvidenceStore, "inspect_cells", spy)
    server = build_processing_mcp_server(
        tmp_path,
        candidate_probe_session=fake_session,
    )
    call_handler = server["instance"]._request_handlers["tools/call"].handler
    executed = asyncio.run(
        call_handler(
            None,
            CallToolRequestParams(
                name="execute_candidate",
                arguments={
                    "script": "print('synthetic')",
                    "base_candidate_id": "base_1",
                    "watch_artifact_name": "output.xlsx",
                    "watch_cells": [{"sheet": "Model", "cell": "B1"}],
                    "observe": [
                        {
                            "kind": "cells",
                            "artifact_name": "output.xlsx",
                            "sheet": "Model",
                            "cells": ["B1"],
                            "fields": ["formula", "calculation"],
                        }
                    ],
                },
            ),
        )
    )
    receipt = _tool_json(executed)
    assert receipt["accepted"] is True
    assert fake_session.execute_count == 1
    assert sorted(calls) == ["input.xlsx", "output.xlsx"]
    assert len(calls) == 2
    assert len(receipt["observations"]) == 2
