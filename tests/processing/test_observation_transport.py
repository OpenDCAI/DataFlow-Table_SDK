"""Full-fact, immutable paging tests; no model API or Excel needed."""
import asyncio
import json

import pytest
from mcp.types import CallToolRequestParams

from tableflow.processing.tools.observation_transport import ObservationTransport
from tableflow.processing.tools.processing_tools import build_processing_mcp_server
from tableflow.processing.runtime.config import DEFAULT_ALLOWED_TOOLS


def large_payload():
    return {
        "candidate_id": "candidate_2",
        "results": [{"query": "Revenue", "matches": [{"sheet": "Model", "cell": f"A{i}", "value": "Revenue"} for i in range(16)]}],
        "cell_contexts": [{"sheet": "Model", "cell": f"A{i}", "formula": "=B1*2", "value": i,
                           "number_format": "0.00%", "context": "实测事实" * 2000} for i in range(16)],
    }


def pages(store, first):
    result = [first]
    while not result[-1]["delivery_complete"]:
        result.append(store.read(**result[-1]["continuation"]["arguments"]))
        assert len(result) < 1000
    for page in result:
        assert len(json.dumps(page, ensure_ascii=False, separators=(",", ":")).encode()) <= 40000
    return result


def test_small_reply_is_byte_identical():
    payload = {"cells": [{"value": 0, "boolean": False, "blank": None, "text": "", "formula": "=1+2"}]}
    assert ObservationTransport().encode_reply(payload) == json.dumps(payload, ensure_ascii=False, allow_nan=False)


def test_paged_partial_failure_is_announced_without_removing_facts():
    from tableflow.processing.tools.observation_transport import _resolve
    payload = {"observations": [
        {"kind": "ranges", "cells": [{"cell": f"A{i}", "value": "事实" * 60} for i in range(700)]},
        {"request_index": 1, "kind": "search", "error": {"code": "invalid_request", "message": "Unsupported scope", "details": {"field": "scope"}}}]}
    store = ObservationTransport()
    first = store.publish(payload)
    notice = first["request_errors"]
    assert notice["total"] == 1 and notice["omitted"] == 0
    assert notice["items"][0]["pointer"] == "/observations/1/error"
    assert first["records"][0]["pointer"].startswith('/observations/0')
    for page in pages(store, first):
        for record in page['records']:
            assert record['value'] == _resolve(payload, record['pointer'])
        if page['offset']:
            assert 'request_errors' not in page
    error_page = store.read('obs_1', pointer=notice['items'][0]['pointer'])
    assert error_page['records'][0]['value'] == payload['observations'][1]['error']


def test_error_notice_bounded_and_not_a_business_validator():
    from tableflow.processing.tools.observation_transport import _request_error_summary, _size
    assert _request_error_summary({'observations': [{'cells': [{'error': {'code': '#REF!'}}]}]}) is None
    assert _request_error_summary({'observations': [{'preview': [[{'error': 'user data'}]]}]}) is None
    summary = _request_error_summary({'observations': [{'error': {'code': 'bad', 'message': '错' * 10000}} for _ in range(40)]})
    assert summary['total'] == 40
    assert len(summary['items']) + summary['omitted'] == 40
    assert all(i['message_truncated'] for i in summary['items'])
    assert _size(summary) < 3200


def test_small_query_error_reply_stays_byte_identical():
    source = {'observations': [{'error': {'code': 'invalid_request', 'message': 'bad fields'}}]}
    assert ObservationTransport().encode_reply(source) == json.dumps(source, ensure_ascii=False, allow_nan=False)


def test_all_large_facts_retrievable_and_query_index_precedes_default_context(tmp_path):
    source = large_payload()
    store = ObservationTransport(tmp_path / "observations")
    first = store.publish(source)
    assert first["records"][0] == {"pointer": "/candidate_id", "value": "candidate_2"}
    assert first["records"][1] == {"pointer": "/results", "value": source["results"]}
    all_records = [r for page in pages(store, first) for r in page["records"]]
    assert len(all_records) == 18
    for index, value in enumerate(source["cell_contexts"]):
        assert {"pointer": f"/cell_contexts/{index}", "value": value} in all_records
    assert all(page["source_identity"]["candidate_id"] == "candidate_2" for page in pages(store, first))


def test_snapshot_is_not_recomputed_and_survives_server_restart(tmp_path):
    folder = tmp_path / "observations"
    store = ObservationTransport(folder)
    source = large_payload()
    first = store.publish(source)
    source["cell_contexts"][0]["value"] = "changed later"
    restarted = ObservationTransport(folder)
    actual = restarted.read(first["observation_id"], pointer="/cell_contexts/0/value")
    assert actual["records"] == [{"pointer": "/cell_contexts/0/value", "value": 0}]
    assert restarted.publish({"next": True})["observation_id"] != first["observation_id"]


def test_json_pointer_escaping_and_false_empty_values():
    store = ObservationTransport()
    page = store.publish({"a/b~c": [False, None, "", []]})
    assert store.read(page["observation_id"], pointer="/a~1b~0c/0")["records"][0]["value"] is False
    for pointer in ["a", "/a~2", "/missing", "/a~1b~0c/-1", "/a~1b~0c/01"]:
        with pytest.raises(ValueError):
            store.read(page["observation_id"], pointer=pointer)


@pytest.mark.parametrize("identity,offset", [("../secret", 0), ("obs_0", 0), ("obs_1", True), ("obs_1", -1)])
def test_invalid_page_parameters_cannot_read_files(identity, offset):
    with pytest.raises(ValueError):
        ObservationTransport().read(identity, offset=offset)


def test_individually_oversized_text_is_not_labeled_as_complete_formula():
    text = '汉字"\\\n' * 20000
    store = ObservationTransport()
    received = pages(store, store.publish({"formula": text}))
    chunks = [r for page in received for r in page["records"]]
    assert all("value" not in chunk and chunk["value_complete"] is False for chunk in chunks)
    assert "".join(chunk["text_chunk"] for chunk in chunks) == text


def test_persistence_failure_keeps_observation_not_candidate_retry(tmp_path):
    folder = tmp_path / "blocked"
    folder.write_text("not a directory", encoding="utf-8")
    store = ObservationTransport(folder)
    first = store.publish(large_payload())
    assert first["persistence_warning"].startswith("snapshot_not_durable")
    assert len(pages(store, first)) > 1


def _range_observation(request_index, *, rows=30, text_size=480):
    text = "事实" * text_size
    facts, preview = [], []
    for row in range(1, rows + 1):
        facts.extend([
            {"cell": f"A{row}", "value": text, "value_available": True},
            {"cell": f"B{row}", "value": row, "value_available": True},
        ])
        preview.append([text, row])
    return {
        "request_index": request_index, "kind": "ranges", "path": "input.xlsx",
        "status": "observed", "results": [{"ranges": [{
            "sheet": f"Sheet {request_index}",
            "requested_range": f"A1:B{rows}", "returned_range": f"A1:B{rows}",
            "range_complete": True, "window": {"truncated": False},
            "coordinate_axes": {"rows": list(range(1, rows + 1)), "columns": ["A", "B"]},
            "preview": preview, "cell_facts": facts,
        }]}],
    }


def test_request_first_delivery_compacts_only_exact_matrix_duplicate_and_covers_each_range(tmp_path):
    from tableflow.processing.tools.observation_transport import _compact_redundant_range_views

    source = {"input_version": "v1", "observations": [
        _range_observation(0), _range_observation(1), _range_observation(2),
    ]}
    compacted, removed_bytes = _compact_redundant_range_views(source)
    assert removed_bytes > 0
    for observation in compacted["observations"]:
        item = observation["results"][0]["ranges"][0]
        assert "preview" not in item and "coordinate_axes" not in item
        assert item["preview_reconstructed_from_cell_facts"] is True
        assert len(item["cell_facts"]) == 60

    store = ObservationTransport(tmp_path / "observations")
    first = store.publish(source)
    assert first["delivery_encoding"] == "requested_facts_delivery_v2"
    assert first["source_read_complete"] is True
    assert {block["request_index"] for block in first["blocks"]} == {0, 1, 2}
    assert len(json.dumps(first, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) <= 40_000

    collected = {0: [], 1: [], 2: []}
    page = first
    while True:
        block_ids = {block["id"] for block in page.get("blocks", [])}
        blocks_by_id = {block["id"]: block for block in page.get("blocks", [])}
        for record in page["records"]:
            if record.get("slice"):
                assert record["block_id"] in block_ids
                block = blocks_by_id[record["block_id"]]
                collected[block["request_index"]].append((record["slice"], record["value"]))
        if page["page_complete"]:
            assert page["requested_facts_complete"] is True
            break
        page = store.read(**page["continuation"]["arguments"])

    for request_index, chunks in collected.items():
        recovered = [None] * 60
        block = next(item for page in pages(store, first) for item in page.get("blocks", [])
                     if item.get("request_index") == request_index)
        defaults = block.get("cell_fact_defaults", {})

        def expand(fact):
            result = dict(fact)
            for key, value in defaults.items():
                if key not in result:
                    result[key] = value
            return result

        for slice_info, values in chunks:
            recovered[slice_info["start"]:slice_info["end"]] = [expand(item) for item in values]
        expected = source["observations"][request_index]["results"][0]["ranges"][0]["cell_facts"]
        assert recovered == expected
        assert defaults == {"value_available": True}


def test_fact_defaults_are_lossless_for_null_false_zero_empty_and_missing_fields():
    from tableflow.processing.tools.observation_transport import _compact_cell_fact_defaults

    facts = [
        {
            "cell": "A1", "value": 0, "formula": "=0", "value_available": True,
            "date_system": None, "display": {"hint": ""}, "data_type": "n",
        },
        {
            "cell": "A2", "value": False, "value_available": False,
            "date_system": None, "display": {"hint": ""}, "data_type": "b",
        },
        {
            "cell": "A3", "value": None, "value_available": True,
            "date_system": None, "display": {"hint": ""}, "data_type": "n",
        },
        {
            "cell": "A4", "value": "", "value_available": True,
            "date_system": None, "display": {"hint": ""},
            # Missing data_type must not be reconstructed as null or omitted.
        },
    ]

    compacted, defaults = _compact_cell_fact_defaults(facts)
    assert defaults["date_system"] is None
    assert defaults["display"]["hint"] == ""
    assert "data_type" not in defaults
    assert [fact["value"] for fact in compacted] == [0, False, None, ""]
    assert compacted[0]["formula"] == "=0"
    assert compacted[0]["value_available"] is True
    assert compacted[1]["value_available"] is False
    assert "data_type" not in compacted[3]

    def restore(fact):
        result = json.loads(json.dumps(fact, ensure_ascii=False))
        for key, value in defaults.items():
            if isinstance(value, dict):
                result.setdefault(key, {}).update(value)
            elif key not in result:
                result[key] = value
        return result

    # The defaults here are flat/nested allowlisted metadata; merge only the
    # nested object instead of replacing any per-cell sibling fields.
    restored = [restore(fact) for fact in compacted]
    assert restored == facts


def test_fact_default_equality_is_type_sensitive_for_boolean_and_number():
    from tableflow.processing.tools.observation_transport import _compact_cell_fact_defaults

    facts = [
        {"cell": "A1", "value": 1, "value_available": True},
        {"cell": "A2", "value": 2, "value_available": 1},
    ]
    compacted, defaults = _compact_cell_fact_defaults(facts)
    assert "value_available" not in defaults
    assert compacted == facts


def test_request_facts_range_blocks_keep_exact_pointer_and_scoped_request_indices():
    from tableflow.processing.tools.observation_transport import ObservationTransport

    range_item = {
        "sheet": "Revenue ", "request_index": 0,
        "requested_range": "A1:B1", "returned_range": "A1:B1",
        "range_complete": True, "preview": [["Revenue", 1]],
        "coordinate_axes": {"rows": [1], "columns": ["A", "B"]},
        "cell_facts": [
            {"cell": "A1", "value": "Revenue", "value_available": True},
            {"cell": "B1", "value": 1, "value_available": True},
        ],
        "range_handle": "range-handle-1",
    }
    source = {"observations": [{
        "request_index": 7, "kind": "ranges", "path": "input.xlsx",
        "results": [{"ranges": [range_item]}],
    }]}
    store = ObservationTransport()
    page = store.publish(source)
    pages = [page]
    while not page["page_complete"]:
        page = store.read(**page["continuation"]["arguments"])
        pages.append(page)

    range_pointer = "/observations/0/results/0/ranges/0"
    all_records = [record for current in pages for record in current["records"]]
    assert not any(record.get("pointer") == range_pointer for record in all_records)
    handle_records = [record for record in all_records
                      if record.get("pointer") == range_pointer + "/range_handle"]
    assert [record["value"] for record in handle_records] == ["range-handle-1"]

    blocks = [block for current in pages for block in current["blocks"]
              if block.get("range_index") == 0]
    assert blocks
    assert all(block["request_index"] == 0 for block in blocks)
    assert all(block["observation_request_index"] == 7 for block in blocks)
    assert {block["id"] for block in blocks} == {blocks[0]["id"]}
    assert pages[-1]["requested_facts_complete"] is True


def test_mid_sized_fact_records_share_the_first_page_across_requests(tmp_path):
    from tableflow.processing.tools.observation_transport import ObservationTransport

    sheets = ["First", "Second", "Third"]
    source = {"path": "input.xlsx", "observations": []}
    expected = {}
    for request_index, sheet in enumerate(sheets):
        facts = [
            {"cell": f"A{row}", "value": f"{row}:" + "x" * 210,
             "value_available": True}
            for row in range(1, 101)
        ]
        expected[sheet] = facts
        source["observations"].append({
            "request_index": request_index, "kind": "ranges", "path": "input.xlsx",
            "status": "observed", "results": [{"ranges": [{
                "sheet": sheet, "requested_range": "A1:A100", "returned_range": "A1:A100",
                "range_complete": True, "cell_facts": facts,
            }]}],
        })

    store = ObservationTransport(tmp_path / "observations")
    first = store.publish(source)
    assert first["delivery_encoding"] == "requested_facts_delivery_v2"
    first_blocks = {
        block["id"]: block for block in first["blocks"] if "range_index" in block
    }
    assert {block["sheet"] for block in first_blocks.values()} == set(sheets)
    first_fact_blocks = {
        record["block_id"] for record in first["records"]
        if record.get("pointer", "").endswith("/cell_facts")
        and isinstance(record.get("value"), list) and record["value"]
    }
    assert first_fact_blocks == set(first_blocks)

    all_pages = pages(store, first)
    facts_by_sheet = {sheet: [] for sheet in sheets}
    defaults_by_sheet = {}
    for page in all_pages:
        for block in page["blocks"]:
            if block.get("sheet") in defaults_by_sheet:
                assert defaults_by_sheet[block["sheet"]] == block.get("cell_fact_defaults", {})
            else:
                defaults_by_sheet[block.get("sheet")] = block.get("cell_fact_defaults", {})
        blocks_by_id = {block["id"]: block for block in page["blocks"]}
        for record in page["records"]:
            if not record.get("pointer", "").endswith("/cell_facts"):
                continue
            block = blocks_by_id[record["block_id"]]
            slice_info = record.get("slice")
            assert isinstance(slice_info, dict)
            restored = []
            for fact in record["value"]:
                fact = dict(fact)
                for key, value in block.get("cell_fact_defaults", {}).items():
                    fact.setdefault(key, value)
                restored.append(fact)
            facts_by_sheet[block["sheet"]].append((slice_info, restored))

    for sheet in sheets:
        recovered = [None] * 100
        for slice_info, facts in facts_by_sheet[sheet]:
            recovered[slice_info["start"]:slice_info["end"]] = facts
        assert recovered == expected[sheet]
    assert all_pages[-1]["requested_facts_complete"] is True


def test_empty_request_results_and_empty_range_lists_survive_mixed_paged_resume(tmp_path):
    from tableflow.processing.tools.observation_transport import ObservationTransport

    large = _range_observation(0, rows=300, text_size=40)
    empty_success = {
        "request_index": 3, "kind": "objects", "path": "empty.xlsx",
        "status": "returned", "results": [],
    }
    empty_failure = {
        "request_index": 4, "kind": "objects", "path": "failed.xlsx",
        "status": "error", "results": [],
        "error": {"code": "object_not_found", "message": "No objects matched."},
    }
    empty_ranges = {
        "request_index": 5, "kind": "ranges", "path": "no-ranges.xlsx",
        "status": "returned", "results": [{"request_index": 5, "ranges": []}],
    }
    source = {"observations": [large, empty_success, empty_failure, empty_ranges]}
    folder = tmp_path / "observations"
    first = ObservationTransport(folder).publish(source)
    assert first["page_complete"] is False

    # Simulate a service restart and reconstruct pages from the durable snapshot.
    restarted = ObservationTransport(folder)
    collected = [restarted.read(first["observation_id"])]
    while not collected[-1]["page_complete"]:
        collected.append(restarted.read(**collected[-1]["continuation"]["arguments"]))
        assert len(collected) < 100
    assert collected[-1]["requested_facts_complete"] is True

    records = [record for page in collected for record in page["records"]]
    blocks = {block["id"]: block for page in collected for block in page["blocks"]}
    success_record = next(record for record in records
                          if record.get("pointer") == "/observations/1")
    assert success_record["value"] == empty_success
    failure_record = next(record for record in records
                          if record.get("pointer") == "/observations/2")
    assert failure_record["value"] == empty_failure
    assert failure_record["value"]["error"] == empty_failure["error"]
    range_record = next(record for record in records
                        if record.get("pointer") == "/observations/3/results/0")
    assert range_record["value"] == {"request_index": 5, "ranges": []}
    assert blocks[range_record["block_id"]]["path"] == "no-ranges.xlsx"
    assert blocks[range_record["block_id"]]["kind"] == "ranges"


@pytest.mark.parametrize("axes", [
    {"rows": [1], "columns": ["A", "WRONG", "C"]},
    {"rows": [True], "columns": ["A", "B", "C"]},
    {"rows": [1], "columns": ["A", "B", "C"], "extra": "must retain"},
    [1, 2, 3],
])
def test_inconsistent_or_malformed_axes_are_not_compacted(axes):
    from tableflow.processing.tools.observation_transport import (
        _compact_redundant_range_views, _preview_is_reconstructed_by_facts,
    )

    item = {
        "returned_range": "A1:C1", "range_complete": True,
        "coordinate_axes": axes, "preview": [[1, 2, 3]],
        "cell_facts": [
            {"cell": "A1", "value": 1},
            {"cell": "B1", "value": 2},
            {"cell": "C1", "value": 3},
        ],
    }
    assert _preview_is_reconstructed_by_facts(item) is False
    payload = {"observations": [{"results": [{"ranges": [item]}]}]}
    unchanged, removed = _compact_redundant_range_views(payload)
    assert removed == 0
    assert unchanged == payload
    assert unchanged["observations"][0]["results"][0]["ranges"][0]["coordinate_axes"] == axes


def test_exact_typed_axes_allow_only_complete_reconstruction():
    from tableflow.processing.tools.observation_transport import _preview_is_reconstructed_by_facts

    item = {
        "returned_range": "A1:C1", "range_complete": True,
        "coordinate_axes": {"rows": [1], "columns": ["A", "B", "C"]},
        "preview": [[1, 2, 3]],
        "cell_facts": [
            {"cell": "A1", "value": 1},
            {"cell": "B1", "value": 2},
            {"cell": "C1", "value": 3},
        ],
    }
    assert _preview_is_reconstructed_by_facts(item) is True


def test_new_delivery_version_survives_restart_and_old_snapshot_keeps_legacy_offsets(tmp_path):
    folder = tmp_path / "observations"
    source = {"observations": [_range_observation(0), _range_observation(1)]}
    store = ObservationTransport(folder)
    first = store.publish(source)
    assert first["delivery_encoding"] == "requested_facts_delivery_v2"
    restarted = ObservationTransport(folder)
    resumed = restarted.read(**first["continuation"]["arguments"])
    assert resumed["delivery_encoding"] == "requested_facts_delivery_v2"

    legacy_source = large_payload()
    (folder / "obs_99.json").write_text(json.dumps(legacy_source), encoding="utf-8")
    legacy = ObservationTransport(folder).read("obs_99")
    assert "delivery_encoding" not in legacy
    assert legacy["records"] == list(__import__(
        "tableflow.processing.tools.observation_transport", fromlist=["_records"]
    )._records(legacy_source))[:len(legacy["records"])]


def test_sequential_request_fact_pages_reuse_the_record_cursor(monkeypatch):
    import tableflow.processing.tools.observation_transport as transport_module

    calls = 0
    original = transport_module._request_fact_records

    def counted(source, **kwargs):
        nonlocal calls
        calls += 1
        yield from original(source, **kwargs)

    monkeypatch.setattr(transport_module, "_request_fact_records", counted)
    store = ObservationTransport()
    first = store.publish({"observations": [_range_observation(0, rows=300, text_size=40)]})
    assert first["page_complete"] is False
    pages = [first]
    while not pages[-1]["page_complete"]:
        pages.append(store.read(**pages[-1]["continuation"]["arguments"]))
        assert len(pages) < 100
    assert len(pages) > 1
    assert calls == 1
    assert pages[-1]["requested_facts_complete"] is True


def test_reader_completeness_is_independent_from_fact_delivery_completeness():
    source = {"observations": [_range_observation(0)]}
    source["observations"][0]["results"][0]["ranges"][0]["range_complete"] = False
    store = ObservationTransport()
    page = store.publish(source)
    assert page["source_read_complete"] is False
    while not page["page_complete"]:
        page = store.read(**page["continuation"]["arguments"])
    assert page["source_read_complete"] is False
    assert page["requested_facts_complete"] is True


def test_real_mcp_text_delivers_each_requested_range_with_identity_and_continuation(tmp_path, monkeypatch):
    import tableflow.processing.tools.processing_tools as mod

    from openpyxl import Workbook
    names = ["Alpha", "Beta", "Gamma"]
    workbook = Workbook()
    workbook.active.title = names[0]
    for name in names[1:]:
        workbook.create_sheet(name)
    workbook.save(tmp_path / "input.xlsx")
    workbook.close()
    source = [_range_observation(index)["results"][0]["ranges"][0] for index in range(3)]
    for index, item in enumerate(source):
        item["sheet"] = names[index]

    source_by_sheet = {item["sheet"]: item for item in source}

    def fake_ranges(_path, requests, **_kwargs):
        return {"ranges": [dict(source_by_sheet[item["sheet"]]) for item in requests]}

    monkeypatch.setattr(mod, "safe_workbook_ranges_preview", fake_ranges)
    server = build_processing_mcp_server(tmp_path, tool_surface="unified")
    handler = server["instance"]._request_handlers["tools/call"].handler

    def invoke(name, arguments):
        result = asyncio.run(handler(None, CallToolRequestParams(name=name, arguments=arguments)))
        assert not result.is_error
        text = result.content[0].text
        assert len(text) < 50_000
        return json.loads(text)

    request = {
        "kind": "ranges", "path": "input.xlsx",
        "ranges": [{"sheet": name, "range": "A1:B30"} for name in names],
    }
    first = invoke("inspect_table", {"requests": [request]})
    assert first["delivery_encoding"] == "requested_facts_delivery_v2"
    first_range_blocks = [block for block in first["blocks"] if "range_index" in block]
    assert {block["sheet"] for block in first_range_blocks} == set(names)
    block_sheets = {block["id"]: block["sheet"] for block in first_range_blocks}
    inline_fact_sheets = set()
    for record in first["records"]:
        block_id = record.get("block_id")
        pointer = record.get("pointer", "")
        value = record.get("value")
        facts = value if pointer.endswith("/cell_facts") and isinstance(value, list) else []
        if pointer.endswith("/cell_facts") and isinstance(record.get("slice"), dict):
            facts = value if isinstance(value, list) else []
        elif isinstance(value, dict) and isinstance(value.get("cell_facts"), list):
            facts = value["cell_facts"]
        if facts and block_id in block_sheets:
            inline_fact_sheets.add(block_sheets[block_id])
    assert inline_fact_sheets == set(names)
    pages_seen = [first]
    current = first
    while not current["page_complete"]:
        current = invoke("read_observation", current["continuation"]["arguments"])
        pages_seen.append(current)
    assert current["requested_facts_complete"] is True
    assert all(page["delivery_encoding"] == "requested_facts_delivery_v2" for page in pages_seen)
    range_blocks = [block for page in pages_seen for block in page["blocks"] if "range_index" in block]
    assert {block["sheet"] for block in range_blocks} == set(names)
    assert all(block["requested_range"] == "A1:B30" for block in range_blocks)
    assert all(block.get("cell_fact_defaults", {}).get("value_available") is True
               for block in range_blocks)
    assert "unless that cell explicitly overrides them" in first["page_contract"]
    assert all(len(json.dumps(page, ensure_ascii=False, separators=(",", ":")).encode()) <= 40_000
               for page in pages_seen)


def test_real_mcp_search_and_continuation_preserve_every_fact_without_requery(tmp_path, monkeypatch):
    import tableflow.processing.tools.processing_tools as mod
    source = large_payload()
    (tmp_path / "input.xlsx").write_bytes(b"synthetic path; query functions mocked")
    calls = []

    def find(*_args, **_kwargs):
        calls.append("search")
        return {"results": source["results"]}

    def inspect(*_args, **_kwargs):
        calls.append("inspect")
        return {"cells": source["cell_contexts"]}

    monkeypatch.setattr(mod, "safe_find_workbook_cells", find)
    monkeypatch.setattr(mod.WorkbookEvidenceStore, "inspect_cells", inspect)
    server = build_processing_mcp_server(tmp_path)
    call = server["instance"]._request_handlers["tools/call"].handler

    def invoke(name, arguments):
        result = asyncio.run(call(None, CallToolRequestParams(name=name, arguments=arguments)))
        assert not result.is_error
        # This is the actual MCP text the Claude host receives. It cannot hit
        # the observed 50k-character persistence threshold (including Unicode).
        assert sum(len(c.text) for c in result.content) < 50000
        return json.loads(result.content[0].text)

    page = invoke("find_workbook_cells", {"path": "input.xlsx", "queries": ["Revenue"]})
    all_records = list(page["records"])
    while not page["delivery_complete"]:
        page = invoke("read_observation", page["continuation"]["arguments"])
        all_records.extend(page["records"])
    assert calls == ["search", "inspect"]
    actual = [r["value"] for r in all_records if r["pointer"].startswith("/cell_contexts/")]
    assert actual == source["cell_contexts"]
    assert "mcp__table_processing__read_observation" in DEFAULT_ALLOWED_TOOLS


def test_actual_mcp_text_keeps_partial_query_failure_and_no_artifact_distinct(tmp_path, monkeypatch):
    import tableflow.processing.tools.processing_tools as mod

    from openpyxl import Workbook

    workbook = Workbook()
    workbook.active.title = "Input"
    workbook.save(tmp_path / "input.xlsx")
    workbook.close()

    def fake_ranges(_path, requests, **_kwargs):
        return {"ranges": [{
            "sheet": item["sheet"], "requested_range": item["range"],
            "returned_range": item["range"], "range_complete": True,
            "preview": [["Revenue"]],
            "cell_facts": [{"cell": "A1", "value": "Revenue", "value_available": True}],
        } for item in requests]}

    monkeypatch.setattr(mod, "safe_workbook_ranges_preview", fake_ranges)

    class NoArtifactSession:
        probe_root = str(tmp_path / "probe")
        excel_recalculation_mode = "off"

        def execute(self, _script, **_kwargs):
            return {
                "accepted": False,
                "candidate_id": "candidate_failed_1",
                "reason": "no_usable_artifact",
                "error": "script exited with returncode 1; no readable workbook was produced",
                "execution": {"ok": False, "returncode": 1, "stderr_tail": "ValueError: invalid input"},
            }

    def make_invoker(session=None):
        server = build_processing_mcp_server(
            tmp_path, tool_surface="unified", candidate_probe_session=session
        )
        handler = server["instance"]._request_handlers["tools/call"].handler

        def invoke(name, arguments):
            result = asyncio.run(handler(None, CallToolRequestParams(name=name, arguments=arguments)))
            assert sum(len(item.text) for item in result.content if hasattr(item, "text")) < 50_000
            return json.loads(result.content[0].text)

        return invoke

    inspect = make_invoker()
    normal = inspect("inspect_table", {"requests": [
        {"kind": "ranges", "path": "input.xlsx", "sheet": "Input", "ranges": ["A1:A1"]},
    ]})
    assert normal["observations"][0]["status"] == "returned"
    assert normal["observations"][0]["read_complete"] is True
    partial = inspect("inspect_table", {"requests": [
        {"kind": "ranges", "path": "input.xlsx", "sheet": "Input", "ranges": ["A1:A1"]},
        {"kind": "not_a_query", "path": "input.xlsx"},
    ]})
    partial_items = partial["observations"]
    assert partial_items[0]["status"] == "returned"
    assert partial_items[0]["results"][0]["ranges"][0]["cell_facts"][0]["value"] == "Revenue"
    assert partial_items[1]["status"] == "invalid_request"

    execute = make_invoker(NoArtifactSession())
    failed = execute("execute_candidate", {"script": "print('no output workbook')"})
    assert failed["accepted"] is False
    assert failed["reason"] == "no_usable_artifact"
    assert failed["error"].startswith("script exited")


@pytest.mark.parametrize(
    "case",
    [
        "direct_33kb",
        "mcp_envelope_36kb",
        "two_small_sheets",
        "oversized_string",
        "chinese_emoji",
    ],
)
def test_transport_boundary_matrix_through_record_page_and_mcp(case, tmp_path, monkeypatch):
    """Exercise representative payloads through the actual inspect/MCP boundary.

    The cases intentionally keep the existing 32KB-record, 40KB-page and host
    50KB-character limits unchanged.  Large values are synthetic observations;
    no provider, Excel, candidate execution, or benchmark scoring is involved.
    """
    from openpyxl import Workbook

    import tableflow.processing.tools.processing_tools as mod

    if case == "direct_33kb":
        values = [("Small", "x" * 32_500)]
    elif case == "mcp_envelope_36kb":
        values = [("Envelope", "y" * 35_500)]
    elif case == "two_small_sheets":
        values = [("Alpha", "north"), ("Beta", "南🧭")]
    elif case == "oversized_string":
        values = [("LongText", "长文本🧪" * 8_000)]
    else:
        values = [("Unicode", "表格📊中文🧭" * 1_200)]

    workbook_path = tmp_path / "input.xlsx"
    book = Workbook()
    book.active.title = values[0][0]
    for sheet_name, _value in values[1:]:
        book.create_sheet(sheet_name)
    book.save(workbook_path)
    book.close()

    source_ranges = [
        {
            "sheet": sheet_name,
            "range": "A1:A1",
            "fields": ["value"],
        }
        for sheet_name, _value in values
    ]
    values_by_sheet = dict(values)
    calls = []

    def fake_ranges(_path, range_requests, **_kwargs):
        calls.extend(range_requests)
        return {
            "ranges": [
                {
                    "sheet": item["sheet"],
                    "requested_range": item["range"],
                    "returned_range": item["range"],
                    "range_complete": True,
                    "cell_facts": [
                        {
                            "sheet": item["sheet"],
                            "cell": "A1",
                            "value": value,
                            "value_available": True,
                        }
                    ],
                }
                for item in range_requests
                for value in [values_by_sheet[item["sheet"]]]
            ]
        }

    monkeypatch.setattr(mod, "safe_workbook_ranges_preview", fake_ranges)
    server = build_processing_mcp_server(tmp_path, tool_surface="unified")
    handler = server["instance"]._request_handlers["tools/call"].handler

    def invoke(name, arguments):
        result = asyncio.run(
            handler(None, CallToolRequestParams(name=name, arguments=arguments))
        )
        assert not result.is_error
        text = result.content[0].text
        # Actual MCP text returned to the host, including the JSON envelope.
        assert len(text) < 50_000
        return text

    request = {"kind": "ranges", "path": "input.xlsx", "ranges": source_ranges}
    first_text = invoke("inspect_table", {"requests": [request]})
    first = json.loads(first_text)
    pages_seen = [first]
    all_records = []
    current = first
    while isinstance(current, dict) and current.get("observation_id"):
        all_records.extend(current.get("records") or [])
        if current.get("delivery_complete") is True:
            break
        continuation = current.get("continuation")
        assert isinstance(continuation, dict)
        assert continuation.get("tool") == "read_observation"
        current = json.loads(invoke("read_observation", continuation["arguments"]))
        pages_seen.append(current)
        assert len(pages_seen) < 100

    assert calls and len(calls) == len(values)
    if case in {"direct_33kb", "mcp_envelope_36kb", "two_small_sheets", "chinese_emoji"}:
        assert "observation_id" not in first
        rendered = first_text
        assert all(value in rendered for _sheet, value in values)
    else:
        assert "observation_id" in first
        string_records = [
            record
            for record in all_records
            if isinstance(record, dict)
            and "text_chunk" in record
            and str(record.get("pointer", "")).endswith("/value")
        ]
        assert string_records
        string_records.sort(key=lambda item: item["character_offset"])
        rebuilt = "".join(item["text_chunk"] for item in string_records)
        assert rebuilt == values[0][1]
        assert all(item["value_complete"] is False for item in string_records)
        assert all(page.get("delivery_complete") is True for page in pages_seen[-1:])

    assert all(
        len(json.dumps(page, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        <= 40_000
        for page in pages_seen
    )


def _request_first_pages(payload):
    store = ObservationTransport()
    seen = [store.publish(payload)]
    while isinstance(seen[-1].get("continuation"), dict):
        seen.append(store.read(**seen[-1]["continuation"]["arguments"]))
        assert len(seen) < 1000
    return seen


def _companion_keys(blocks):
    """Level-qualified keys, excluding the plain observation_index counter."""
    prefixes = ("identity_", "observation_", "result_", "range_")
    return {
        key for block in blocks for key in block
        if key != "observation_index" and key.startswith(prefixes)
    }


def test_shadowed_observation_context_keeps_the_outer_value():
    """A deeper result must not silently replace the observation's own context.

    The manifest is flat, so `kind`/`status` from a result would otherwise make
    the observation envelope unreproducible: the pages would no longer contain
    `kind="objects"` / `status="returned"` anywhere.
    """
    payload = {"observations": [{
        "request_index": 0, "kind": "objects", "status": "returned", "path": "input.xlsx",
        "coordinate_read_complete": True, "fields_complete": True, "read_complete": True,
        "results": [{
            "kind": "chart", "status": "observed", "source": "saved_ooxml",
            "version_bound_to": "input", "total_count": 1, "truncated": False,
            "objects": [{"kind": "chart", "id": "S!chart:Chart 1", "name": "Chart 1",
                         "sheet": "S", "location": "A1", "chart_type": "BarChart",
                         "series_count": 0, "series": []}],
        }],
    }]}
    pages_seen = _request_first_pages(payload)
    blocks = [block for page in pages_seen for block in (page.get("blocks") or [])]
    scoped = [block for block in blocks if block.get("observation_index") == 0]
    assert scoped, "no block manifest was emitted for the observation"

    # the flat manifest still carries the deeper value under the plain key
    assert any(block.get("kind") == "chart" for block in scoped)
    # and the observation's own values survive instead of being dropped
    assert any(block.get("observation_kind") == "objects" for block in scoped), \
        "the observation's own kind was shadowed and not preserved"
    assert any(block.get("observation_status") == "returned" for block in scoped), \
        "the observation's own status was shadowed and not preserved"


def test_agreeing_context_adds_no_companion_key():
    """The companion only appears on a real conflict, so agreeing scopes cost nothing."""
    payload = {"observations": [{
        "request_index": 0, "kind": "objects", "status": "observed", "path": "input.xlsx",
        "results": [{
            "kind": "objects", "status": "observed", "source": "saved_ooxml",
            "total_count": 0, "truncated": False, "objects": [],
        }],
    }]}
    pages_seen = _request_first_pages(payload)
    blocks = [block for page in pages_seen for block in (page.get("blocks") or [])]
    assert blocks, "no block manifest was emitted for the observation"
    assert not _companion_keys(blocks), \
        f"a companion key was emitted without a conflict: {_companion_keys(blocks)}"


def test_equal_outer_scopes_keep_every_shadowed_identity():
    """Two scopes agree, a third disagrees: both agreeing origins must survive.

    `_context_value(identity, observation, result, range)` flattens four scopes
    into one manifest. If the observation and the result carry the same value and
    only the range differs, tracking a single "previous scope" would name just
    one of them and silently drop the observation's own value -- the one a
    consumer needs in order to read the observation envelope.
    """
    from tableflow.processing.tools.observation_transport import _context_value

    merged = _context_value({}, {"kind": "A"}, {"kind": "A"}, {"kind": "B"})
    assert merged["kind"] == "B"
    assert merged["observation_kind"] == "A"
    assert merged["result_kind"] == "A"


def test_context_without_any_conflict_adds_no_identity_keys():
    """Agreement at every scope stays a single value, with no companion keys."""
    from tableflow.processing.tools.observation_transport import _context_value

    assert _context_value({}, {"kind": "A"}, {"kind": "A"}, {"kind": "A"}) == {"kind": "A"}
    assert _context_value({}, {"kind": "A"}, {"kind": "A"}) == {"kind": "A"}
    assert _context_value({}, {"kind": "A"}) == {"kind": "A"}
    # A later scope that simply omits the key is not a conflict either.
    assert _context_value({}, {"kind": "A"}, {}, {"status": "returned"}) == {
        "kind": "A", "status": "returned"}


def test_request_first_page_contract_states_pointers_and_side_effects():
    """The contract shipped to the model must not lose these two guarantees."""
    payload = {"observations": [{
        "request_index": 0, "kind": "cells", "status": "returned",
        "results": [{"ranges": [{"sheet": "S", "returned_range": "A1:B2", "range_complete": True,
                                 "cell_facts": [{"cell": "A1", "value": 1}, {"cell": "B1", "value": 2},
                                                {"cell": "A2", "value": 3}, {"cell": "B2", "value": 4}]}]}],
    }]}
    contract = _request_first_pages(payload)[0]["page_contract"]
    assert "JSON pointers" in contract
    assert "not a new workbook read or execution" in contract
    assert "observation_kind" in contract, \
        "the contract must tell the model the companion key exists"
