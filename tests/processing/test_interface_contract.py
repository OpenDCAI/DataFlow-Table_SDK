from __future__ import annotations

from datetime import date, datetime
import pytest
from types import SimpleNamespace
from unittest.mock import Mock

from tableflow.processing.agents.orchestrator import _compact_repair_context_for_prompt
from tableflow.processing.runtime.workbook_contract import (
    WorkbookProtocolError,
    normalize_enum,
    normalize_string_list,
    require_string,
)
from tableflow.processing.runtime.workbook_operations import (
    WorkbookOperations,
    _is_missing_worksheet_error,
    _looks_like_transport_error,
)


class com_error(Exception):
    """Small pywin32-shaped test double; the real integration uses pywintypes."""


def test_com_error_hresult_distinguishes_excel_property_from_rpc_disconnect():
    property_error = com_error("Excel property unavailable")
    property_error.hresult = -2146827284  # 0x800A03EC, ordinary Excel error
    property_error.excepinfo = (0, "Microsoft Excel", "Property unavailable", None, 0, -2146827284)
    assert _looks_like_transport_error(property_error) is False

    disconnected = com_error("server disconnected")
    disconnected.hresult = -2147417848  # RPC_E_DISCONNECTED
    assert _looks_like_transport_error(disconnected) is True


class _AddressRange:
    def __init__(self, address):
        self.Address = address


class _EmptyCollection:
    Count = 0


def _pivot_fixture(*, broken_column_range=False):
    class Pivot:
        TableRange1 = _AddressRange("$A$1:$D$6")
        TableRange2 = None
        RowRange = _AddressRange("$A$2:$A$6")
        PageRange = None
        DataBodyRange = _AddressRange("$B$2:$D$6")
        RowGrand = False
        ColumnGrand = False
        RowFields = _EmptyCollection()
        ColumnFields = _EmptyCollection()
        PageFields = _EmptyCollection()
        DataFields = _EmptyCollection()

        @property
        def ColumnRange(self):
            if broken_column_range:
                error = com_error("ColumnRange is not available for this layout")
                error.hresult = -2146827284  # ordinary Excel property error
                raise error
            return _AddressRange("$B$1:$D$1")

    return Pivot()


def test_pivot_result_keeps_native_body_and_publishes_leaf_only_when_proven():
    api = WorkbookOperations(SimpleNamespace(), lambda _, action: action())
    result = api._pivot_operation_result("Model", "Pivot1", _pivot_fixture())
    assert result["read_status"] == "complete"
    assert result["result_ranges"]["native_data_body"] == ["B2:D6"]
    assert result["result_ranges"]["data"] == ["B2:D6"]
    assert result["range_partition_status"] == "complete"


def test_optional_pivot_property_does_not_poison_successful_mutation():
    api = WorkbookOperations(SimpleNamespace(), lambda _, action: action())
    result = api._pivot_operation_result(
        "Model", "Pivot1", _pivot_fixture(broken_column_range=True)
    )
    assert result["result_ranges"]["native_data_body"] == ["B2:D6"]
    assert result["result_ranges"]["data"] == ["B2:D6"]
    assert result["range_partition_status"] == "complete"
    assert result["read_status"] == "partial"
    assert any(item["property"] == "ColumnRange" for item in result["read_errors"])


@pytest.mark.parametrize("flags,proven", [
    ((False,) * 12, True), ((True,) + (False,) * 11, False),
    (None, False), ((False,), False),
])
def test_pivot_grand_totals_off_does_not_prove_subtotals_absent(flags, proven):
    pivot = _pivot_fixture()
    pivot.RowFields = SimpleNamespace(
        Count=1, Item=lambda _: SimpleNamespace(Subtotals=flags, Name="Group"),
    )
    api = WorkbookOperations(SimpleNamespace(), lambda _, action: action())
    result = api._pivot_operation_result("Model", "Pivot1", pivot)
    assert (result["range_partition_status"] == "complete") is proven
    assert bool(result["result_ranges"]["data"]) is proven
    assert result["result_ranges"]["native_data_body"] == ["B2:D6"]


@pytest.mark.parametrize('value', [0, False, '', None, 42263.0, '#DIV/0!'])
def test_native_fact_values_do_not_require_a_status_enum(value):
    target = SimpleNamespace(Value2=value, Formula='=A1', NumberFormat='General')
    book = SimpleNamespace(Date1904=False, Worksheets=SimpleNamespace(
        Item=lambda _: SimpleNamespace(Range=lambda _: target)))
    calculation = {'mode': 'off', 'workbook_revision': 0, 'recalculated_for_revision': None}
    api = WorkbookOperations(book, lambda _, action: action(), before_read=lambda _: calculation)
    facts = api.read_facts('Model', 'B1')
    cell = facts['cells'][0]
    assert cell['value'] == value
    assert cell['value_available'] is True
    assert cell['calculated_value'] == value
    assert cell['calculation_status'] == 'live_excel_read'  # compatibility/provenance
    assert facts['calculation'] == calculation  # off is never labelled fresh
    assert facts['read_complete'] is True


def _editable_chart():
    axis = SimpleNamespace(HasTitle=True, AxisTitle=SimpleNamespace(Text='Original axis'),
        TickLabels=SimpleNamespace(NumberFormat='General'), ReversePlotOrder=False,
        MinimumScale=0, MaximumScale=10, MinimumScaleIsAuto=True, MaximumScaleIsAuto=True,
        Type=2, AxisGroup=1)
    line = SimpleNamespace(Name='Series', Formula='=SERIES(,Model!$A$1:$A$2,Model!$B$1:$B$2,1)',
                           MarkerStyle=8, Smooth=False, HasDataLabels=False,
                           Trendlines=lambda: SimpleNamespace(Count=0))
    chart = SimpleNamespace(ChartType=4, HasLegend=True, Legend=SimpleNamespace(Position=-4152),
        HasTitle=True, ChartTitle=SimpleNamespace(Text='Original'),
        Axes=lambda *args: axis if args else [SimpleNamespace(Type=1, AxisGroup=1, **{
            k:v for k,v in vars(axis).items() if k not in {'Type', 'AxisGroup'}}), axis],
        SeriesCollection=lambda index=None: line if index else SimpleNamespace(Count=1))
    container = SimpleNamespace(Name='Sales', Chart=chart, Left=20, Top=20, Width=480, Height=300)
    api = WorkbookOperations(SimpleNamespace(), lambda _, action: action())
    api._chart_object = lambda sheet, name: container
    return api, container, chart, axis, line


def test_existing_chart_updates_only_explicit_properties_and_reports_actual_state():
    api, container, chart, axis, line = _editable_chart()
    api.update_chart('Model', 'Sales', legend=False)
    info = api.chart_info('Model', 'Sales')
    assert info['legend'] is False and info['legend_position'] is None
    assert info['title'] == 'Original'
    assert info['series'][0]['markers'] == 'circle'
    assert info['read_complete'] is True
    assert container.Width == 480 and axis.AxisTitle.Text == 'Original axis'
    api.update_chart('Model', 'Sales', legend_position='bottom', title='', y_title='', markers='none')
    assert chart.HasLegend is True and chart.Legend.Position == -4107
    assert chart.HasTitle is False and axis.HasTitle is False
    assert line.MarkerStyle == -4142
    assert api.workbook_revision == 2


def test_chart_noop_and_bad_options_do_not_mutate():
    api, _, chart, _, _ = _editable_chart()
    api.update_chart('Model', 'Sales', legend=None)
    assert api.workbook_revision == 0
    for options in ({'legend': False, 'legend_position': 'bottom'}, {'legend': 'false'},
                    {'height': 0}, {'marker': 'circle'}, {'y_axis': {'minimum': 3, 'maximum': 2}},
                    {'y_axis': {'number_format': 4}}, {'x_axis': {'minimum': 0}}):
        with pytest.raises(WorkbookProtocolError):
            api.update_chart('Model', 'Sales', **options)
        assert api.workbook_revision == 0 and api.mutation_started is False
    assert chart.HasLegend is True


def test_axis_update_and_partial_query_failures_are_explicit():
    api, _, chart, axis, _ = _editable_chart()
    api.update_chart('Model', 'Sales', y_axis={'minimum': 1, 'maximum': 'auto',
                                             'number_format': '0.0%', 'reverse_order': True})
    assert axis.MinimumScale == 1 and axis.MaximumScaleIsAuto is True
    assert axis.TickLabels.NumberFormat == '0.0%' and axis.ReversePlotOrder is True
    del chart.ChartTitle
    info = api.chart_info('Model', 'Sales')
    assert info['title'] is None and info['read_complete'] is False
    assert any(e['property'] == 'title' for e in info['read_errors'])


def test_new_object_facades_use_the_existing_ipc(monkeypatch):
    call = Mock(return_value={'read_complete': True})
    monkeypatch.setattr(tableflow_workbook, '_call', call)
    workbook = tableflow_workbook.Workbook('input.xlsx', 'output.xlsx')
    workbook.update_chart('Model', 'Sales', legend=False)
    assert call.call_args.args == ('update_chart',)
    assert call.call_args.kwargs == {'sheet': 'Model', 'name': 'Sales', 'legend': False}
    workbook.chart_info('Model', 'Sales')
    assert call.call_args.args == ('chart_info',)
    workbook.format_info('Model', 'A1:B2')
    assert call.call_args.args == ('format_info',)


def test_format_query_is_bounded_before_com():
    api = WorkbookOperations(SimpleNamespace(), lambda _, action: action())
    with pytest.raises(WorkbookProtocolError, match='1000 cells'):
        api.format_info('Model', 'A1:B1000')
    assert api.mutation_started is False
from tableflow.processing.runtime.workbook_service import (
    _begin_request_boundary,
    _service_error_details,
)
from tableflow.processing.runtime.workbook_service import safe_name
from tableflow.processing.sandbox import tableflow_workbook
from tableflow.processing.runtime.candidate_probe import _resolve_sheet_identity
from tableflow.processing.tools.processing_tools import _normalize_observe_requests
from tableflow.processing.tools import processing_tools


def test_structural_formula_read_does_not_claim_fresh_calculation():
    target = SimpleNamespace(Value2=42263.0, Formula='=A1', NumberFormat='General')
    book = SimpleNamespace(
        Date1904=False,
        Worksheets=SimpleNamespace(
            Item=lambda _: SimpleNamespace(Range=lambda _: target)
        ),
    )
    api = WorkbookOperations(
        book,
        lambda _, action: action(),
        before_read=lambda _: {
            'mode': 'would_recalculate',
            'workbook_revision': 0,
            'recalculated_for_revision': 0,
        },
    )
    facts = api.read_facts('Model', 'B1', calculate=False)
    assert facts['calculation']['mode'] == 'not_requested'
    assert facts['calculation']['recalculated_for_revision'] is None
    assert facts['cells'][0]['value'] == 42263.0
    assert facts['cells'][0]['calculated_value'] == 42263.0
    assert facts['cells'][0]['calculation_status'] == 'not_requested'


def test_workbook_facade_returns_created_sheet_name_and_retains_result(monkeypatch):
    def fake_call(method, **_params):
        if method == 'add_sheet':
            tableflow_workbook._CALL_STATE.operation_result = {
                'operation': 'add_sheet',
                'sheet': 'New',
                'workbook_revision': 1,
                'result_ranges': {'used': []},
            }
            return ['New', 'Model']
        raise AssertionError(method)

    monkeypatch.setattr(tableflow_workbook, '_call', fake_call)
    workbook = tableflow_workbook.Workbook('input.xlsx', 'output.xlsx')
    result = workbook.add_sheet('New', 0)
    assert result == 'New'
    assert workbook.last_operation_result['operation'] == 'add_sheet'
    assert workbook.operation_results == [workbook.last_operation_result]


class _OneRowRange:
    def __init__(self):
        self.Value2 = (1, 2, 3)
        self.Formula = (1, 2, 3)
        self.NumberFormat = 'General'


class _OneRowSheet:
    def Range(self, _address):
        return _OneRowRange()


class _OneRowWorkbook:
    Date1904 = False

    def __init__(self):
        self.Worksheets = SimpleNamespace(Item=lambda _name: _OneRowSheet())


class _ExistingPivots:
    def __init__(self, names):
        self._names = list(names)

    def __call__(self, index=None):
        if index is None:
            return SimpleNamespace(Count=len(self._names))
        if type(index) is int and 1 <= index <= len(self._names):
            return SimpleNamespace(Name=self._names[index - 1])
        raise KeyError(index)


class _PivotSheet:
    def __init__(self, names):
        self.PivotTables = _ExistingPivots(names)


class _PivotWorkbook:
    Date1904 = False

    def __init__(self, names):
        self.Worksheets = SimpleNamespace(Item=lambda _name: _PivotSheet(names))


def test_read_normalizes_flat_com_vector_to_declared_row():
    api = WorkbookOperations(_OneRowWorkbook(), lambda _stage, action: action())
    assert api.read("Model", "A1:C1") == [[1, 2, 3]]


def test_live_range_observation_preserves_flat_cells_and_range_boundary():
    api = WorkbookOperations(
        _OneRowWorkbook(), lambda _stage, action: action(), artifact_name="output.xlsx"
    )
    observed = api.observe([{
        "kind": "ranges",
        "artifact_name": "output.xlsx",
        "sheet": "Model",
        "ranges": ["A1:C1"],
        "fields": ["value", "formula"],
    }])
    item = observed["results"][0]
    assert [cell["value"] for cell in item["cells"]] == [1, 2, 3]
    assert item["ranges"][0]["requested_range"] == "A1:C1"
    assert item["ranges"][0]["returned_range"] == "A1:C1"
    assert item["ranges"][0]["range_complete"] is True


def test_live_observation_does_not_swallow_transport_failure():
    def disconnected(_stage, _action):
        raise RuntimeError("RPC server disconnected")

    api = WorkbookOperations(_OneRowWorkbook(), disconnected)
    with pytest.raises(WorkbookProtocolError) as raised:
        api.observe([{
            "kind": "cells", "sheet": "Model", "cells": ["A1"],
            "fields": ["value"],
        }])
    assert raised.value.code == "worksheet_resolution_failed"
    assert raised.value.details["transport_error"] is True


def test_format_result_reports_conditional_formula_as_changed_property():
    target = SimpleNamespace(FormatConditions=SimpleNamespace(Count=0))
    api = WorkbookOperations(SimpleNamespace(), lambda _stage, action: action())
    result = api._format_operation_result(
        "Model", "A1:A3", target,
        {"conditional_formula": "=A1>0"},
    )
    assert result["changed_properties"] == ["conditional_formula"]
    assert result["conditional_rule_count"] == 0


@pytest.mark.parametrize("value", [(1, 2), ((1, 2),), ((1,), (2,))])
def test_one_cell_matrix_rejects_non_equivalent_shapes(value):
    from tableflow.processing.runtime.workbook_contract import normalize_matrix

    with pytest.raises(ValueError, match="unexpected matrix shape"):
        normalize_matrix(value, 1, 1)


def test_one_cell_matrix_accepts_scalar_and_unique_com_wrappers():
    from tableflow.processing.runtime.workbook_contract import normalize_matrix

    assert normalize_matrix(7, 1, 1) == [[7]]
    assert normalize_matrix((7,), 1, 1) == [[7]]
    assert normalize_matrix(((7,),), 1, 1) == [[7]]


@pytest.mark.parametrize("value", [date(2026, 9, 11), datetime(2026, 9, 11, 8, 30)])
def test_date_objects_are_explicitly_unsupported_at_the_facade_abi(value):
    with pytest.raises(TypeError, match="Unsupported workbook parameter type"):
        tableflow_workbook._json_scalar(value)


def test_string_contract_preserves_object_whitespace_but_enum_is_normalized():
    assert require_string(" Revenue ", "sheet") == " Revenue "
    assert normalize_string_list([" Revenue "], "fields") == [" Revenue "]
    assert normalize_enum("  ROW  ", "axis", {"row", "column"}) == "row"


def test_sheet_identity_does_not_trim_a_meaningful_name():
    names = ["Model", "Model "]
    assert _resolve_sheet_identity(names, "Model") == ("Model", "exact")
    assert _resolve_sheet_identity(names, "model") == ("Model", "casefold_unique")
    assert _resolve_sheet_identity(names, " model") == (None, "not_found")
    assert _resolve_sheet_identity(names, 1) == (None, "invalid_type")


def test_sheet_lookup_does_not_mask_transport_failures():
    assert _is_missing_worksheet_error(KeyError("missing")) is True
    assert _is_missing_worksheet_error(RuntimeError("Invalid index")) is True
    assert _is_missing_worksheet_error(RuntimeError("Excel server disconnected")) is False


def test_service_poison_classifies_unknown_worksheet_transport_state():
    api = SimpleNamespace(operation_phase="validation", mutation_started=False, workbook_revision=0)
    error = WorkbookProtocolError(
        "worksheet_resolution_failed",
        "Worksheet lookup failed",
        operation="read",
        phase="read",
        side_effects="unknown",
    )
    details, poisoned = _service_error_details(
        error,
        method="read",
        request_id="req-read",
        api=api,
        poisoned=False,
    )
    assert poisoned is True
    assert details["phase"] == "read"
    assert details["side_effects"] == "unknown"


def test_unknown_worker_method_is_validation_and_does_not_poison():
    error = WorkbookProtocolError(
        "unknown_method",
        "Unknown workbook method: typo",
        operation="typo",
        request_id="req-unknown",
    )
    details, poisoned = _service_error_details(
        error,
        method="typo",
        request_id="req-unknown",
        api=SimpleNamespace(operation_phase="validation", mutation_started=False, workbook_revision=0),
        poisoned=False,
    )
    assert poisoned is False
    assert details["phase"] == "validation"
    assert details["side_effects"] == "none"


def test_request_boundary_prevents_previous_write_from_poisoning_bad_next_request():
    """A prior successful write cannot reclassify the next request's typo."""

    api = WorkbookOperations(_OneRowWorkbook(), lambda _stage, action: action())
    api.begin_operation("write")
    api.write("Model", "A1", 7)
    assert api.workbook_revision == 1
    assert api.mutation_started is True

    # This is the service-loop boundary, executed before it validates the
    # second request's parameters. The failed request performs no COM action.
    _begin_request_boundary(api)
    error = WorkbookProtocolError(
        "unknown_parameter",
        "Unknown workbook parameter(s): matrxi",
        operation="write",
        request_id="bad-after-write",
    )
    details, poisoned = _service_error_details(
        error,
        method="write",
        request_id="bad-after-write",
        api=api,
        poisoned=False,
    )
    assert poisoned is False
    assert details["phase"] == "validation"
    assert details["side_effects"] == "none"
    assert api.workbook_revision == 1

    # A following legal request still executes and preserves the mutation
    # history. Service-owned poison is intentionally not reset by the helper.
    api.begin_operation("write")
    api.write("Model", "A1", 8)
    assert api.workbook_revision == 2
    _begin_request_boundary(api)
    _, still_poisoned = _service_error_details(
        error,
        method="write",
        request_id="bad-after-poison",
        api=api,
        poisoned=True,
    )
    assert still_poisoned is True


def test_duplicate_pivot_name_is_rejected_before_cache_creation():
    api = WorkbookOperations(_PivotWorkbook(["RevenuePivot"]), lambda _stage, action: action())
    api.begin_operation("pivot")
    with pytest.raises(WorkbookProtocolError) as raised:
        api.pivot("Model", "RevenuePivot")
    assert raised.value.code == "duplicate_pivot_name"
    assert api.mutation_started is False
    assert api.workbook_revision == 0


def test_safe_name_checks_relative_parent_links(tmp_path):
    root = tmp_path / "workspace"
    root.mkdir()
    target = tmp_path / "outside"
    target.mkdir()
    link = root / "linked"
    try:
        link.symlink_to(target, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation is unavailable in this environment")
    with pytest.raises(ValueError, match="outside|link"):
        safe_name(root, "linked/output.xlsx")


def test_observe_request_rejects_non_string_kind_and_addresses():
    normalized, error = _normalize_observe_requests(
        [
            {"kind": 1, "sheet": "Model", "cells": ["A1"]},
            {"kind": "cells", "sheet": "Model", "cells": [1]},
        ]
    )
    assert error is None
    assert normalized[0]["status"] == "invalid_request"
    assert normalized[1]["status"] == "invalid_request"


def test_mcp_inventory_exposes_apply_patch_and_optional_tabular_fields(monkeypatch, tmp_path):
    captured = {}

    def capture_server(*, name, tools):
        captured["name"] = name
        captured["tools"] = list(tools)
        return {"name": name, "tools": list(tools)}

    monkeypatch.setattr(processing_tools, "create_sdk_mcp_server", capture_server)
    processing_tools.build_processing_mcp_server(tmp_path)
    by_name = {item.name: item for item in captured["tools"]}
    assert "apply_cell_patch" in by_name
    assert all(
        item.input_schema.get("additionalProperties") is False
        for item in captured["tools"]
    )
    assert by_name["describe_tabular_input"].input_schema["required"] == ["path"]
    assert by_name["value_counts"].input_schema["required"] == ["path", "column"]
    assert by_name["describe_tabular_input"].input_schema["additionalProperties"] is False


def test_flat_vector_at_bare_anchor_is_rejected_without_orientation_guess():
    api = WorkbookOperations(_OneRowWorkbook(), lambda _stage, action: action())
    api.begin_operation("write")
    with pytest.raises(WorkbookProtocolError, match="one-row or one-column"):
        api.write("Model", "A1", [1, 2])
    assert api.mutation_started is False


def test_validation_failure_does_not_poison_but_mutation_does():
    api = WorkbookOperations(_OneRowWorkbook(), lambda _stage, action: action())
    api.begin_operation("write")
    with pytest.raises(ValueError):
        api.write("Model", "A1:B1", [[1]])
    assert api.mutation_started is False
    api._begin_mutation()
    assert api.mutation_started is True


def test_service_classifies_protocol_error_as_no_side_effect():
    api = SimpleNamespace(operation_phase="validation", mutation_started=False, workbook_revision=0)
    error = WorkbookProtocolError(
        "invalid_integer",
        "index must be an integer",
        operation="edit_axis",
        request_id="req-1",
    )
    details, poisoned = _service_error_details(
        error,
        method="edit_axis",
        request_id="req-1",
        api=api,
        poisoned=False,
    )
    assert poisoned is False
    assert details["code"] == "invalid_integer"
    assert details["side_effects"] == "none"
    assert details["request_id"] == "req-1"


def test_service_binds_parameter_error_to_current_request_and_revision():
    api = SimpleNamespace(operation_phase="validation", mutation_started=False, workbook_revision=7)
    error = WorkbookProtocolError("invalid_boolean", "formulas must be a JSON boolean")
    details, poisoned = _service_error_details(
        error, method="write", request_id="req-current", api=api,
    )
    assert details["operation"] == "write"
    assert details["request_id"] == "req-current"
    assert details["workbook_revision"] == 7
    assert details["phase"] == "validation"
    assert details["side_effects"] == "none"
    assert poisoned is False


def test_service_keeps_preflight_open_validation_non_poisoning():
    details, poisoned = _service_error_details(
        ValueError("Close the current workbook first"),
        method="open",
        request_id="req-open",
        api=SimpleNamespace(operation_phase="idle", mutation_started=False, workbook_revision=0),
        poisoned=False,
        lifecycle_started=False,
    )
    assert poisoned is False
    assert details["phase"] == "validation"
    assert details["side_effects"] == "none"


def test_service_classifies_started_mutation_as_partial_and_poisoned():
    api = SimpleNamespace(operation_phase="mutation", mutation_started=True, workbook_revision=1)
    details, poisoned = _service_error_details(
        RuntimeError("COM write failed"),
        method="write",
        request_id="req-2",
        api=api,
        poisoned=False,
    )
    assert poisoned is True
    assert details["phase"] == "mutation"
    assert details["side_effects"] == "partial"


def test_protocol_error_after_mutation_cannot_be_downgraded_to_validation():
    api = SimpleNamespace(operation_phase="mutation", mutation_started=True, workbook_revision=3)
    error = WorkbookProtocolError(
        "late_validation_error",
        "object property was not serializable",
        operation="chart",
        request_id="req-3",
    )
    details, poisoned = _service_error_details(
        error,
        method="chart",
        request_id="req-3",
        api=api,
        poisoned=False,
    )
    assert poisoned is True
    assert details["phase"] == "mutation"
    assert details["side_effects"] == "partial"


def test_facade_preserves_primary_exception_when_rollback_fails(monkeypatch, tmp_path):
    def call(method, **_params):
        if method == "open":
            return {"output_path": str(tmp_path / "output.xlsx")}
        if method == "close":
            raise tableflow_workbook.WorkbookOperationError(
                "worker unavailable", method=method, request_id="close-1"
            )
        return None

    monkeypatch.setattr(tableflow_workbook, "_call", call)
    with pytest.raises(ValueError) as raised:
        with tableflow_workbook.open_workbook("input.xlsx", "output.xlsx"):
            raise ValueError("script failure")
    notes = getattr(raised.value, "__notes__", [])
    assert "script failure" in str(raised.value)
    assert any("cleanup failed" in note for note in notes)


def test_facade_rejects_stale_response_identity(tmp_path, monkeypatch):
    mailbox = tmp_path / "mailbox"
    mailbox.mkdir()
    monkeypatch.setenv("DF_WORKBOOK_MAILBOX", str(mailbox))
    monkeypatch.setenv("DF_WORKBOOK_TIMEOUT", "1")

    def write_wrong_response():
        request = next(mailbox.glob("*.request"))
        response = request.with_suffix(".response")
        response.write_text(
            '{"ok": true, "request_id": "other", "method": "read", "result": []}',
            encoding="utf-8",
        )
        request.unlink()

    # The facade itself waits for a response, so use a tiny polling thread to
    # emulate a stale worker reply without starting Excel.
    import threading

    thread = threading.Thread(target=lambda: (threading.Event().wait(0.02), write_wrong_response()))
    thread.start()
    with pytest.raises(tableflow_workbook.WorkbookOperationError, match="different request"):
        tableflow_workbook._call("read", sheet="Model", address="A1")
    thread.join(timeout=1)


def test_repair_prompt_projection_drops_legacy_hashes_but_keeps_contract_fact():
    compact = _compact_repair_context_for_prompt(
        {
            "public_evidence": {
                "objective_sha256": "secret-fingerprint",
                "inputs": [{"name": "input.xlsx", "sha256": "another-fingerprint"}],
                "workbook_task_contract_present": True,
                "data_profile_schema_version": "profile.v1",
            },
            "previous_candidate": {
                "attempt_index": 2,
                "artifact_hashes": {"output.xlsx": "candidate-fingerprint"},
            },
            "failure_trace": {"artifact_sha256": "trace-fingerprint", "line": 7},
            "formula_validation": {
                "hard_issues": [{"code": "new_error", "artifact_hash": "issue-fingerprint"}],
            },
        }
    )
    rendered = str(compact)
    assert "sha256" not in rendered
    assert "fingerprint" not in rendered
    assert compact["public_evidence"] == {
        "workbook_task_contract_present": True,
        "data_profile_schema_version": "profile.v1",
    }


def test_facade_rejects_unsupported_request_value_before_delivery(monkeypatch, tmp_path):
    mailbox = tmp_path / "mailbox"
    mailbox.mkdir()
    monkeypatch.setenv("DF_WORKBOOK_MAILBOX", str(mailbox))
    with pytest.raises(tableflow_workbook.WorkbookOperationError) as raised:
        tableflow_workbook._call("write", sheet="Model", address="A1", matrix={1, 2})
    assert raised.value.details["code"] == "invalid_request_payload"
    assert raised.value.details["side_effects"] == "none"
    assert not list(mailbox.glob("*.request"))
