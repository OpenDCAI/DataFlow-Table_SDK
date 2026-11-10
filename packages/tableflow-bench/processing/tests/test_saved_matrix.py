"""Saved matrix inspection: real OOXML, no Excel or provider calls."""
import hashlib
import json
import socket
from pathlib import Path

import pytest
from openpyxl import Workbook
from openpyxl.utils.cell import range_boundaries
from tableflow.processing import ProcessingTask, ProcessingClaudeSDKConfig
from tableflow.processing.runtime.swe_workspace import WorkspaceOwner, WorkspaceRequestError
from tableflow.processing.agents.swe_controller import make_config


@pytest.fixture
def owner(tmp_path, monkeypatch):
    def forbid(*args, **kwargs):
        raise AssertionError('Network is forbidden')
    monkeypatch.setattr(socket.socket, 'connect', forbid)
    source = tmp_path / 'book.xlsx'
    book = Workbook()
    ws = book.active
    ws.title = 'Data'
    ws.append(['label', 0, False, None, '=B1+1'])
    ws['C13'] = .315
    ws['GR50000'].number_format = '0.00'  # inflated styled dimension, no content
    book.save(source)
    book.close()
    obj = WorkspaceOwner(ProcessingTask('Inspect.', [source], tmp_path / 'delivery'),
                         tmp_path / 'owner', native_enabled=False)
    try:
        yield obj
    finally:
        obj.close()


def test_dense_matrix_preserves_coordinates_blanks_zero_false_and_formula(owner):
    source = owner.root / 'input/book.xlsx'
    before = hashlib.sha256(source.read_bytes()).hexdigest()
    result = owner.dispatch('view_xlsx', {'path': 'input/book.xlsx', 'sheet': 'Data', 'address': 'A1:F1'})
    assert result['values'] == [['label', 0, False, None, '=B1+1', None]]
    assert type(result['values'][0][1]) is int and type(result['values'][0][2]) is bool
    assert result['axes'] == {'rows': [1], 'columns': ['A', 'B', 'C', 'D', 'E', 'F']}
    assert result['complete'] is True and result['read_only'] is True
    assert owner.model_view(result)['values'] == result['values']
    assert hashlib.sha256(source.read_bytes()).hexdigest() == before
    assert owner._task_excel_host is None


def test_extent_ignores_styled_empty_cells_and_lists_sheets(owner):
    listing = owner.view_xlsx('input/book.xlsx')
    assert listing['sheets'][0]['sheet'] == 'Data'
    result = owner.view_xlsx('input/book.xlsx', sheet='Data')
    assert result['address'] == 'A1:E13'
    assert result['values'][12] == [None, None, .315, None, None]
    cached = owner.view_xlsx('input/book.xlsx', sheet='Data', address='E1', formulas=False)
    assert isinstance(cached['values'][0][0], dict)  # missing cache is not a blank or zero


def test_bounded_rectangles_cover_the_exact_request_without_overlap(owner):
    result = owner.view_xlsx('input/book.xlsx', sheet='Data', address='C10:Z72')
    assert result['address'] == 'C10:V59' and result['complete'] is False
    rectangles = [result['address'], *result['remaining_ranges']]
    cells = set()
    for address in rectangles:
        c1, r1, c2, r2 = range_boundaries(address)
        block = {(r, c) for r in range(r1, r2+1) for c in range(c1, c2+1)}
        assert not cells & block
        cells |= block
    assert cells == {(r, c) for r in range(10, 73) for c in range(3, 27)}


def test_long_unicode_values_have_lossless_saved_continuation(owner):
    book = Workbook()
    book.active['A1'] = '长输出🌲' * 4000
    book.save(owner.root / 'work/long.xlsx')
    book.close()
    result = owner.view_xlsx('work/long.xlsx', address='A1')
    assert result['complete'] is False and result['handle']
    saved = json.loads(owner._logs[result['handle']].read_text(encoding='utf8'))
    assert saved['values'] == [['长输出🌲' * 4000]]
    page = owner.observe(cursor=result['handle'] + ':0', limit=1000)
    assert page and not page.get('error')


@pytest.mark.parametrize('kwargs', [dict(path='../book.xlsx'),
    dict(path='input/book.xlsx', mode='bad'), dict(path='input/book.xlsx', formulas=1),
    dict(path='input/book.xlsx', mode='list', address='A1'),
    dict(path='input/book.xlsx', address='A0')])
def test_invalid_requests_are_rejected(owner, kwargs):
    with pytest.raises(WorkspaceRequestError):
        owner.view_xlsx(**kwargs)


def test_basic_matrix_tool_is_available_without_precise_queries_or_excel(owner):
    config = make_config(owner, ProcessingClaudeSDKConfig(swe_allow_paid=False, swe_precise_queries=False))
    tools = {t['function']['name']: t['function'] for t in config.tools.tools}
    assert 'view_xlsx' in tools and 'table_native' not in tools
    assert tools['view_xlsx']['parameters']['properties']['mode']['enum'] == ['list', 'content', 'styles']
    assert 'requests' not in tools['table_observe']['parameters']['properties']


def test_offline_agent_can_read_a_matrix_then_execute_and_submit(tmp_path):
    from tableflow.processing import ProcessingClaudeSDKEntry, OutputArtifactContract
    source = tmp_path/'input.xlsx'
    book = Workbook()
    book.active.append(['year', 0, False, None])
    book.save(source)
    book.close()
    cfg = ProcessingClaudeSDKConfig(output_root=tmp_path/'runs', swe_allow_paid=False,
        swe_native_excel=False, swe_offline_actions=[
            {'tool': 'view_xlsx', 'arguments': {'path': 'input/input.xlsx', 'address': 'A1:D1'}},
            {'tool': 'run_python', 'arguments': {'code':
                'from openpyxl import load_workbook\nw=load_workbook("input/input.xlsx")\nw.save("output/result.xlsx")\nw.close()'}},
            {'tool': 'submit', 'arguments': {'paths': ['output/result.xlsx']}}])
    result = ProcessingClaudeSDKEntry(cfg).run_task(ProcessingTask('Keep the supplied cells.',
        [source], tmp_path/'delivery', output_artifact_contract=OutputArtifactContract('workbook', ('result.xlsx',))))
    assert result.success and Path(result.selected_artifacts[0]).is_file()
    request = json.loads((Path(result.run_dir)/'private/model-request-2.json').read_text('utf8'))
    visible = json.dumps(request['messages'], ensure_ascii=False)
    assert 'worksheet_matrix_v1' in visible
    observation = next(json.loads(message['content']) for message in request['messages']
        if message.get('message_type') == 'observation' and 'worksheet_matrix_v1' in message.get('content', ''))
    assert observation['values'] == [['year', 0, False, None]]
    assert all(call.get('paid') is False for call in json.loads(
        (Path(result.run_dir)/'private/calls.json').read_text('utf8')))
