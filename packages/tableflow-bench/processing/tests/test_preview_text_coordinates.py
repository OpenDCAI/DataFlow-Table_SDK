from copy import deepcopy
import json

from tableflow.processing.tools.observation_transport import _page_text_coordinates, ObservationTransport


def block():
    return {"pointer": "/observations/0/results/0", "value": {
        "sheet": "A ", "returned_range": "C35:E37",
        "coordinate_axes": {"rows": [35, 36, 37], "columns": ["C", "D", "E"]},
        "preview": [[None, "Cost", 0], [False, "=A1", ""], ["Total", "日期", 123.4]]}}


def test_coordinates_are_exact_not_inferred_labels():
    record = block()
    original = deepcopy(record)
    assert _page_text_coordinates([record]) == [{
        "source_pointer": record["pointer"], "sheet": "A ",
        "text_cells_by_address": {"D35": "Cost", "C37": "Total", "D37": "日期"}}]
    assert record == original


def test_invalid_axes_or_shapes_are_not_guessed():
    for alteration in ("rows", "shape", "range", "huge"):
        record = block()
        if alteration == "rows":
            record["value"]["coordinate_axes"]["rows"] = [1, 2, 3]
        elif alteration == "shape":
            record["value"]["preview"][1].pop()
        elif alteration == "range":
            record["value"]["returned_range"] = "invalid"
        else:
            record["value"]["returned_range"] = "A1:XFD1048576"
        assert _page_text_coordinates([record]) == []


def test_cells_without_previews_need_no_redundant_index():
    assert _page_text_coordinates([{"pointer": "/cells", "value": [{"cell": "B37", "value": "Total"}]}]) == []


def test_inline_dict_and_string_share_coordinate_aid_without_mutation():
    source = {"observations": [{"kind": "sheet", "results": [block()["value"]]}]}
    before = deepcopy(source)
    for payload in (source, json.dumps(source, ensure_ascii=False)):
        result = json.loads(ObservationTransport().encode_reply(payload))
        aid = result.pop("preview_text_coordinates")
        assert aid[0]["text_cells_by_address"]["C37"] == "Total"
        assert result == before
        assert "continuation" not in result
    assert source == before


def test_inline_oversize_aid_is_omitted_not_truncated_or_paged():
    source = block()["value"]
    source["preview"][0][1] = "x" * 5000
    original = json.dumps(source, ensure_ascii=False)
    assert ObservationTransport().encode_reply(source) == original


def test_existing_annotation_is_not_overwritten():
    source = {**block()["value"], "preview_text_coordinates": "existing"}
    assert json.loads(ObservationTransport().encode_reply(source)) == source
