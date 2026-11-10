"""Layered native contracts: real provider schema, full preflight, no Excel/API."""
import copy
import json
import socket
from unittest.mock import Mock

import pytest
from jsonschema import Draft202012Validator

from tableflow.processing import ProcessingClaudeSDKConfig
from tableflow.processing.agents import swe_controller as controller
from tableflow.processing.runtime.workbook_contract import WORKBOOK_PARAMETER_CONTRACTS
from test_workspace_surface import owner


CALLS = [
    ('read', {'sheet': 'Sheet', 'address': 'A1:B2'}),
    ('write', {'sheet': 'Sheet', 'address': 'A1', 'matrix': [[1]]}),
    ('sheets', {}),
    ('add_sheet', {'name': 'New', 'position': 2}),
    ('copy_range', {'sheet': 'Sheet', 'address': 'A1', 'to_sheet': 'Sheet', 'to_address': 'B1'}),
    ('edit_axis', {'sheet': 'Sheet', 'axis': 'row', 'action': 'insert', 'index': 2}),
    ('objects', {'sheet': 'Sheet'}),
    ('chart_info', {'sheet': 'Sheet', 'name': 'Sales'}),
    ('format_info', {'sheet': 'Sheet', 'address': 'A1'}),
    ('format', {'sheet': 'Sheet', 'address': 'A1', 'conditional_formula': '=A1>0', 'fill': '#FF0000'}),
    ('filter', {'sheet': 'Sheet', 'address': 'A1:B3', 'field': 1, 'criteria': '>0'}),
    ('pivot', {'sheet': 'Sheet', 'name': 'P', 'source_sheet': 'Sheet', 'source_range': 'A1:B3',
               'destination': 'E1', 'rows': ['City'], 'values': [{'field': 'Sales', 'aggregate': 'sum'}]}),
    ('chart', {'sheet': 'Sheet', 'name': 'Sales', 'kind': 'line',
               'series': [{'sheet': 'Sheet', 'x': 'A2:A3', 'y': 'B2:B3'}],
               'data_labels': {'show_value': True}, 'legend_position': 'bottom'}),
    ('update_chart', {'sheet': 'Sheet', 'name': 'Sales', 'title': 'Updated',
                      'markers': 'circle', 'smooth': True}),
    ('calculate', {'focus_cells': ['Sheet!A1']}),
]


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def reject(*args, **kwargs):
        raise AssertionError('No network or paid requests in native contract tests')
    monkeypatch.setattr(socket.socket, 'connect', reject)
    monkeypatch.setattr(socket.socket, 'connect_ex', reject)


@pytest.fixture(scope='module')
def native_surface(tmp_path_factory):
    obj = owner(tmp_path_factory.mktemp('surface'))
    try:
        cfg = controller.make_config(obj, ProcessingClaudeSDKConfig(swe_allow_paid=False))
        yield next(t['function'] for t in cfg.tools.tools if t['function']['name'] == 'table_native')
    finally:
        obj.close()


def test_all_methods_remain_discoverable_and_surface_is_bounded(native_surface):
    methods = native_surface['parameters']['properties']['operations']['items']['properties']['method']['enum']
    assert set(methods) == {m for m, _ in CALLS}
    assert len(json.dumps(native_surface)) < 6500
    assert 'table_help(topic="native",name=method)' in native_surface['description']


@pytest.mark.parametrize('method,arguments', CALLS)
def test_common_and_advanced_calls_still_fit_provider_schema(native_surface, method, arguments):
    Draft202012Validator(native_surface['parameters']).validate({
        'source': 'input/book.xlsx', 'output': 'work/result.xlsx',
        'operations': [{'method': method, 'arguments': arguments}],
    })


@pytest.mark.parametrize('method,arguments', CALLS)
def test_optional_allowlists_still_reject_before_any_execution(tmp_path, method, arguments):
    obj = owner(tmp_path)
    try:
        before = (obj.root / 'input/book.xlsx').read_bytes()
        execute = Mock(side_effect=AssertionError('Invalid operation executed'))
        obj._execute_native_operations = execute
        obj._calculate = execute
        obj._edit_calculate_read = execute
        args = {**arguments, 'unknown_option': True}
        result = obj.dispatch('table_native', {'source': 'input/book.xlsx', 'output': 'work/result.xlsx',
            'operations': [{'method': method, 'arguments': args}]})
        assert result['status'] == 'rejected'
        assert execute.call_count == 0
        assert (obj.root / 'input/book.xlsx').read_bytes() == before
        assert not (obj.root / 'work/result.xlsx').exists()
    finally:
        obj.close()


@pytest.mark.parametrize('method', ['chart', 'update_chart', 'pivot', 'format', 'filter'])
def test_advanced_methods_reach_unchanged_executor(tmp_path, native_surface, method):
    obj = owner(tmp_path)
    try:
        args = copy.deepcopy(dict(CALLS)[method])
        execute = Mock(return_value={'status': 'offline-executor-reached'})
        obj._execute_native_operations = execute
        obj.native(source='input/book.xlsx', output='work/result.xlsx',
                   operations=[{'method': method, 'arguments': args}])
        assert execute.call_count == 1
        assert execute.call_args.args[2][0] == {'method': method, 'arguments': args}
    finally:
        obj.close()


def test_named_help_retains_full_contract_without_changing_tools(tmp_path, native_surface):
    obj = owner(tmp_path)
    try:
        before = json.dumps(native_surface, sort_keys=True)
        obj._sdk = Mock(return_value={})  # Help metadata only; no reader or Excel needed.
        for method in ('chart', 'update_chart', 'pivot', 'format', 'filter'):
            result = obj.help('native', method)
            allowed, required = WORKBOOK_PARAMETER_CONTRACTS[method]
            assert set(result['accepted_parameters']) == allowed
            assert set(result['required_parameters']) == required
            assert set(result['arguments_schema']['propertyNames']['enum']) == allowed
            assert result['json_example']['operations']
        assert json.dumps(native_surface, sort_keys=True) == before
    finally:
        obj.close()


def test_write_alias_rejection_and_large_calculation_observation(native_surface):
    schema = Draft202012Validator(native_surface['parameters'])
    body = {'source': 'input/book.xlsx', 'output': 'work/result.xlsx', 'operations': [
        {'method': 'write', 'arguments': {'sheet': 'Sheet', 'address': 'A1', 'values': [[1]]}}]}
    schema.validate(body)
    body['operations'][0]['arguments']['matrix'] = [[2]]
    assert list(schema.iter_errors(body))
    body['operations'] = [{'method': 'calculate', 'arguments': {'focus_cells': ['Sheet!A1'] * 33}}]
    schema.validate(body)
