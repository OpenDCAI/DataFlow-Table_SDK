"""Typed writes and object observations through the existing public runtime.

Synthetic fixtures only. No benchmark reference answers or provider calls.
"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from openpyxl import Workbook, load_workbook
from openpyxl.chart import BarChart, Reference
from openpyxl.chart.series import SeriesLabel
from openpyxl.chart.data_source import StrRef

from tableflow.processing.runtime.workbook_evidence_store import WorkbookEvidenceStore
from tableflow.processing.runtime.workbook_operations import WorkbookOperations
from tableflow.processing.runtime.workbook_contract import WorkbookProtocolError
from tableflow.processing.sandbox.python_runner import run_solution_script


@pytest.mark.parametrize('label,expected,status', [
    (SeriesLabel(v='China'), {'source_kind': 'literal', 'value': 'China'}, 'observed'),
    (SeriesLabel(v='A2'), {'source_kind': 'literal', 'value': 'A2'}, 'observed'),
    (SeriesLabel(v=''), {'source_kind': 'literal', 'value': ''}, 'observed'),
    (SeriesLabel(strRef=StrRef(f="'Model'!$B$1")),
     {'source_kind': 'strRef', 'formula': "'Model'!$B$1"}, 'observed'),
    (None, None, 'absent'),
])
def test_series_names_are_not_replaced_by_null(tmp_path, label, expected, status):
    book = Workbook()
    sheet = book.active
    sheet.title = 'Model'
    sheet.append(['Month', 'Sales'])
    sheet.append([1, 10])
    chart = BarChart()
    chart.add_data(Reference(sheet, min_col=2, min_row=2, max_row=2))
    chart.series[0].tx = label
    sheet.add_chart(chart, 'D1')
    path = tmp_path / 'names.xlsx'
    book.save(path)
    book.close()
    result = WorkbookEvidenceStore().inspect_objects(path, kind='chart')
    series = result['objects'][0]['series'][0]
    assert series['title'] == expected
    assert series['title_status'] == status


def test_literal_encoding_is_uniform_and_mixed_formulas_preserve_constants():
    target = SimpleNamespace(NumberFormat='0.00')
    matrix = [['001', '1,234', '', "'text", '=A1', False, None, 12]]
    WorkbookOperations._write_matrix(target, matrix)
    assert target.Formula == (("'001", "'1,234", "'", "''text", "'=A1", False, None, 12),)
    WorkbookOperations._write_matrix(target, matrix, formulas=True)
    assert target.Formula[0][4] == '=A1'
    assert target.NumberFormat == '0.00'


@pytest.mark.integration
@pytest.mark.parametrize('date1904', [False, True])
def test_real_excel_typed_write_copy_and_same_field_pivot(tmp_path, date1904):
    from openpyxl.utils.datetime import MAC_EPOCH
    workspace, output = tmp_path / 'in', tmp_path / 'out'
    workspace.mkdir()
    output.mkdir()
    book = Workbook()
    if date1904:
        book.epoch = MAC_EPOCH
    sheet = book.active
    sheet.title = 'Model'
    for row in [('Category', 'Amount', 'Period'), ('A', 1, 'Q1'),
                ('A', 2, 'Q2'), ('B', 3, 'Q1')]:
        sheet.append(row)
    for row in sheet['E1:R2']:
        for cell in row:
            cell.number_format = '0.00'
    sheet['A20'] = 45000
    sheet['A20'].number_format = 'yyyy-mm-dd'
    formats = [['General', '0.00', '0%', 'yyyy-mm-dd'],
               ['General', '0.00', '0%', 'yyyy-mm-dd'],
               ['0.000', 'General', '0.0%', 'General']]
    for r, row in enumerate(formats, 25):
        for c, value in enumerate(row, 2):
            sheet.cell(r, c).number_format = value
            sheet.cell(r + 10, c).number_format = value  # untouched format control
    book.save(workspace / 'input.xlsx')
    book.close()
    body = '''import argparse, json
from tableflow_workbook import open_workbook
p=argparse.ArgumentParser(); p.add_argument('--input'); p.add_argument('--output_path_dir'); p.parse_args()
with open_workbook('input.xlsx','output.xlsx') as w:
    values=['001','1447,1830,1686,766','2026-01-02','1E3','=A1',"'text",'',None,False,0,42263.0,'+1','-1','@x']
    w.write('Model','E1:R1',values)
    assert w.read('Model','E1:R1')[0] == values, w.read('Model','E1:R1')
    w.copy_range('Model','E1:R1','Model','E2:R2',mode='values')
    assert w.read('Model','E2:R2')[0] == values
    w.write('Model','T1:V1',[['=1+1','001',False]],formulas=True)
    facts=w.read_facts('Model','T1:V1')
    assert {c['cell']:c['value'] for c in facts['cells']} == {'T1':2,'U1':'001','V1':False}
    w.write('Model','E3',"'literal")
    assert w.read('Model','E3') == [["'literal"]]
    w.write('Model','B20','=45001-A20',formulas=True)
    w.write('Model','B25:E27',[['=45001-$A$20']*4 for _ in range(3)],formulas=True)
    w.copy_range('Model','A20','Model','C20',mode='values')
    w.copy_range('Model','B20','Model','D20',mode='formulas')
    w.format('Model','E20',number_format='0.000')
    w.write('Model','E20','=45001-A20',formulas=True)
    w.copy_range('Model','A20','Model','F20',mode='all')
    w.copy_range('Model','A20','Model','G20',mode='formats')
    w.pivot('Model','Counts',source_sheet='Model',source_range='A1:C4',destination='A8',
            rows=['Category'],values=[{'field':'Category','aggregate':'count'}])
    w.pivot('Model','Multi',source_sheet='Model',source_range='A1:C4',destination='J8',
            rows=['Category'],columns=['Period'],values=[{'field':'Amount','aggregate':'sum'},
            {'field':'Amount','aggregate':'count'}])
    print(json.dumps({'facts':facts,'objects':w.objects('Model')}))
'''
    script_root = tmp_path / 'scripts'
    script_root.mkdir()
    script = script_root / 'test.py'  # script and output need not share a parent
    script.write_text(body, encoding='utf-8')
    result = run_solution_script(script_path=script, input_dir=workspace, output_dir=output,
                                 timeout_sec=180, workbook_recalculation_mode='auto')
    assert result.ok, (result.stdout, result.stderr)
    saved = load_workbook(output / 'output.xlsx', data_only=False)
    sheet = saved['Model']
    assert sheet['E1'].value == '001' and sheet['F1'].value == '1447,1830,1686,766'
    assert sheet['K1'].value == '' and sheet['L1'].value is None
    assert sheet['E3'].value == "'literal"
    assert sheet['E2'].value == '001'
    assert all(c.number_format == '0.00' for row in sheet['E1:R2'] for c in row)
    assert sheet['T1'].value == '=1+1'
    assert sheet['B20'].number_format == 'General'
    assert sheet['C20'].number_format == 'General'
    assert sheet['D20'].number_format == 'General'
    assert sheet['D20'].value == '=45001-C20'
    assert sheet['E20'].number_format == '0.000'
    assert sheet['F20'].number_format == sheet['G20'].number_format == sheet['A20'].number_format
    assert [[sheet.cell(r, c).number_format for c in range(2, 6)]
            for r in range(25, 28)] == [[sheet.cell(r, c).number_format for c in range(2, 6)]
                                      for r in range(35, 38)]
    assert len(sheet._pivots[0].rowFields) == 1
    assert len(sheet._pivots[1].dataFields) == 2
    saved.close()


@pytest.mark.parametrize('kind,options', [
    ('scatter', {'subtype': 'smooth_no_markers', 'markers': 'circle'}),
    ('scatter', {'subtype': 'lines', 'smooth': True}),
    ('pie', {'trendlines': [{'series': 1, 'type': 'linear'}]}),
    ('line', {'data_labels': {'show_percentage': True}}),
    ('line', {'data_labels': {'enabled': False, 'show_value': True}}),
    ('line', {'data_labels': {'unexpected': True}}),
    ('line', {'trendlines': [{'series': 1, 'type': 'polynomial', 'order': 7}]}),
    ('line', {'trendlines': [{'series': 1, 'type': 'linear', 'period': 2}]}),
    ('line', {'trendlines': [{'series': 1, 'type': 'moving_average', 'period': 2, 'display_equation': True}]}),
    ('column', {'subtype': 'stacked', 'trendlines': [{'series': 1, 'type': 'linear'}]}),
])
def test_invalid_chart_contracts_rejected_before_com(kind, options):
    with pytest.raises(WorkbookProtocolError):
        WorkbookOperations._chart_options(options, kind)


@pytest.mark.parametrize('options', [
    {'data_labels': {'series': [2]}}, {'data_labels': {'series': [1, 1]}},
    {'trendlines': [{'series': 2, 'type': 'linear'}]},
    {'trendlines': [{'series': 1, 'type': 'moving_average', 'period': 3}]},
])
def test_series_contracts_are_bounded(options):
    with pytest.raises(WorkbookProtocolError):
        WorkbookOperations._validate_chart_series_options(options, 1, [3])


@pytest.mark.integration
def test_native_chart_labels_trends_and_subtypes_create_update_query(tmp_path):
    workspace, output = tmp_path / 'in', tmp_path / 'out'
    workspace.mkdir()
    output.mkdir()
    book = Workbook()
    sheet = book.active
    sheet.title = 'Model'
    for row in [('X', 'Y'), (1, 2), (2, 4), (3, 8), (4, 16)]:
        sheet.append(row)
    book.save(workspace / 'input.xlsx')
    book.close()
    body = '''import argparse,json
from tableflow_workbook import open_workbook, WorkbookOperationError
p=argparse.ArgumentParser(); p.add_argument('--input'); p.add_argument('--output_path_dir'); p.parse_args()
with open_workbook('input.xlsx','output.xlsx') as w:
    data=[{'sheet':'Model','x':'A2:A5','y':'B2:B5','name':'Actual'}]
    w.chart('Model','Measured','scatter',data,subtype='lines_no_markers',
            data_labels={'show_value':True,'position':'above'},
            trendlines=[{'series':1,'type':'linear','display_equation':True,'display_r_squared':True}])
    info=w.chart_info('Model','Measured')
    assert info['read_complete'], info
    assert info['excel_chart_type']==75 and info['series'][0]['data_labels']['show_value'] is True, info
    assert info['series'][0]['trendlines'][0]['type']=='linear', info
    w.update_chart('Model','Measured',legend=False)
    unchanged=w.chart_info('Model','Measured')
    assert unchanged['series'][0]['trendline_count']==1
    assert unchanged['series'][0]['data_labels']['show_value'] is True
    try:
        w.update_chart('Model','Measured',data_labels={'series':[2],'show_value':True})
    except WorkbookOperationError as exc:
        assert exc.details['side_effects']=='none'
    else:
        raise AssertionError('invalid series mutated')
    w.update_chart('Model','Measured',subtype='smooth_no_markers',data_labels=False,trendlines=[])
    after=w.chart_info('Model','Measured')
    assert after['read_complete'], after
    assert after['excel_chart_type']==73 and after['series'][0]['data_labels']['present'] is False
    assert after['series'][0]['trendline_count']==0
    for kind,options in {'column':['clustered','stacked','percent_stacked'],
                         'bar':['clustered','stacked','percent_stacked'],
                         'line':['standard','stacked','percent_stacked'],
                         'area':['standard','stacked','percent_stacked'],
                         'scatter':['markers','lines','lines_no_markers','smooth','smooth_no_markers'],
                         'pie':['standard']}.items():
        for subtype in options:
            name=kind+'_'+subtype
            w.chart('Model',name,kind,data,subtype=subtype)
            check=w.chart_info('Model',name)
            assert check['read_complete'] and check['subtype']==subtype, check
    w.update_chart('Model','pie_standard',data_labels={'show_percentage':True,'position':'best_fit'})
    pie=w.chart_info('Model','pie_standard')
    assert pie['read_complete'] and pie['series'][0]['data_labels']['show_percentage'] is True, pie
    for type_ in ['linear','logarithmic','power','exponential','polynomial','moving_average']:
        spec={'series':1,'type':type_}
        if type_=='polynomial': spec['order']=2
        if type_=='moving_average': spec['period']=2
        w.update_chart('Model','Measured',trendlines=[spec])
        check=w.chart_info('Model','Measured')
        assert check['read_complete'] and check['series'][0]['trendlines'][0]['type']==type_, check
    w.update_chart('Model','Measured',data_labels={'show_value':True},trendlines=[{'series':1,'type':'linear'},
        {'series':1,'type':'polynomial','order':2}])
    assert w.chart_info('Model','Measured')['series'][0]['trendline_count']==2
    print(json.dumps({'before':info,'after':after,'pie':pie}))
'''
    script = tmp_path / 'chart.py'
    script.write_text(body, encoding='utf-8')
    result = run_solution_script(script_path=script, input_dir=workspace, output_dir=output,
                                 timeout_sec=180, workbook_recalculation_mode='auto')
    assert result.ok, (result.stdout, result.stderr)
    facts = WorkbookEvidenceStore().inspect_objects(output / 'output.xlsx', kind='chart', limit=100)
    measured = next(c for c in facts['objects'] if c['native_name'] == 'Measured')
    assert measured['series'][0]['title'] == {'source_kind': 'literal', 'value': 'Actual'}
    assert measured['series'][0]['trendlines'][0]['type'] == 'linear'
    assert len(measured['series'][0]['trendlines']) == 2
    assert measured['series'][0]['data_labels']['show_value'] is True
