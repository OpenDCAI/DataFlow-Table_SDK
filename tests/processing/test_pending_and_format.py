from types import SimpleNamespace
from unittest.mock import Mock
import pytest
from tableflow.processing.runtime.excel_recalculation import calculate_open_workbook
from tableflow.processing.runtime.workbook_operations import (
    WorkbookOperations,
    _localize_number_format_color_names,
)
from tableflow.processing.runtime.workbook_contract import WorkbookProtocolError
from tableflow.processing.runtime.workbook_service import _service_error_details


def test_formula_text_read_does_not_recalculate_but_value_read_does():
    api = object.__new__(WorkbookOperations)
    target = SimpleNamespace(Value2=3, HasFormula=True, Formula='=1+2')
    api._range = Mock(return_value=(target, 1, 1))
    api._safe_read_call = lambda stage, fn: fn()
    api._before_read = Mock()
    api.workbook_revision = 1
    assert api.read('Sheet1', 'A1', formulas=True) == [['=1+2']]
    api._before_read.assert_not_called()
    assert api.read('Sheet1', 'A1') == [[3]]
    api._before_read.assert_called_once_with(1)


@pytest.mark.parametrize('has_formula, expected_calls', [(False, 0), (True, 1), (None, 1)])
def test_value_read_only_skips_calculation_for_proven_constants(has_formula, expected_calls):
    api = object.__new__(WorkbookOperations)
    target = SimpleNamespace(Value2=3, HasFormula=has_formula, Formula='=1+2')
    api._range = Mock(return_value=(target, 1, 1))
    api._safe_read_call = lambda stage, fn: fn()
    api._before_read = Mock()
    api.workbook_revision = 1
    assert api.read('Sheet1', 'A1') == [[3]]
    assert api._before_read.call_count == expected_calls


def test_constant_facts_are_not_a_claim_of_workbook_recalculation():
    api = object.__new__(WorkbookOperations)
    target = SimpleNamespace(Value2=-103952, HasFormula=False, Formula='-103952', NumberFormat='General')
    api._range = Mock(return_value=(target, 1, 1))
    api._safe_read_call = lambda stage, fn: fn()
    api._before_read = Mock()
    api._workbook = SimpleNamespace(Date1904=False)
    api.workbook_revision = 1
    facts = api.read_facts('Sheet1', 'E26')
    api._before_read.assert_not_called()
    assert facts['cells'][0]['value'] == -103952
    assert facts['calculation']['mode'] == 'not_needed'
    assert facts['calculation']['recalculated_for_revision'] is None


@pytest.mark.parametrize('property_error', [True, False])
def test_only_explicit_numberformat_rejection_reaches_model(property_error):
    exc = RuntimeError('COM error')
    if property_error:
        exc.excepinfo = (0, 'Microsoft Excel', 'Unable to set NumberFormat property', None, 0, -2146827284)
    else:
        exc.hresult = -2147417848  # RPC disconnected; never blame generated code.
    class Target:
        @property
        def NumberFormat(self): return 'General'
        @NumberFormat.setter
        def NumberFormat(self, value): raise exc
    api = object.__new__(WorkbookOperations)
    api._workbook = SimpleNamespace()
    api._range = Mock(return_value=(Target(), 1, 1))
    api._begin_mutation = Mock()
    api._record_mutation = Mock()
    with pytest.raises(WorkbookProtocolError if property_error else RuntimeError) as caught:
        api.format('Sheet1', 'A1', number_format='bad')
    if property_error:
        details, poisoned = _service_error_details(caught.value, method='format', request_id='one',
            api=SimpleNamespace(mutation_started=True, operation_phase='mutation', workbook_revision=1))
        assert details['model_actionable'] is True and poisoned
        assert details['side_effects'] == 'partial'
        assert details['details']['actual'] == 'bad'
    else:
        assert caught.value is exc


def test_number_format_named_color_is_localized_without_changing_other_tokens():
    language_settings = SimpleNamespace(LanguageID=lambda kind: 2052)
    workbook = SimpleNamespace(
        Application=SimpleNamespace(LanguageSettings=language_settings)
    )
    requested = '$#,##0.00_);[Red]($#,##0.00);"[Red]";[<=0]General'
    applied, language_id = _localize_number_format_color_names(workbook, requested)
    assert language_id == 2052
    assert applied == '$#,##0.00_);[红色]($#,##0.00);"[Red]";[<=0]General'


def test_number_format_unknown_ui_language_is_not_rewritten():
    language_settings = SimpleNamespace(LanguageID=lambda kind: 1041)
    workbook = SimpleNamespace(
        Application=SimpleNamespace(LanguageSettings=language_settings)
    )
    requested = '$#,##0.00_);[Red]($#,##0.00)'
    assert _localize_number_format_color_names(workbook, requested) == (requested, 1041)
