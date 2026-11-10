"""Optional replay of public benchmark inputs; no model or Excel calls."""
import json
import os
from pathlib import Path

import pytest
from tableflow.processing.runtime.formula_observation import ENCODING, expand, byte_size


@pytest.mark.dataset
@pytest.mark.parametrize('category,uid,sheet,address',[
    ('Template','02_01',None,'B12:F13'),
    ('Debugging','04_01','PP&E, Debt, NWC','A1:P50'),
    ('Financial_Model','11_01',None,'A1:T50'),
])
def test_real_public_reader_matches_plain_view(tmp_path,monkeypatch,category,uid,sheet,address):
    import hashlib,subprocess
    from tableflow.processing import ProcessingTask
    from tableflow.processing.runtime.swe_workspace import WorkspaceOwner
    from tableflow.processing.runtime.workbook_streaming import StreamingWorkbook
    def deny(*a,**k):raise AssertionError('No Excel or subprocess in reader replay')
    monkeypatch.setattr(subprocess,'Popen',deny)
    configured = os.getenv('TABLEFLOW_TEST_SB2_DATA_ROOT')
    if not configured:
        pytest.skip('Set TABLEFLOW_TEST_SB2_DATA_ROOT for optional dataset replay')
    data = Path(configured).expanduser().resolve() / category
    entry=next(r for r in json.loads((data/'dataset.json').read_text('utf-8-sig')) if str(r['id'])==uid)
    source=data/entry['spreadsheet_path'];before=hashlib.sha256(source.read_bytes()).hexdigest()
    with StreamingWorkbook(source) as book:sheet=sheet or book.sheet_names[0]
    task=ProcessingTask('Inspect public input.',[source],tmp_path/'delivered');owners=[];views=[]
    try:
        for flag in [False,True]:
            owner=WorkspaceOwner(task,tmp_path/str(flag),native_enabled=False,formula_patterns=flag);owners.append(owner)
            value=owner.view_xlsx(next(iter(owner.inputs)),sheet=sheet,address=address)
            if value.get('handle') in owner._logs:value=json.loads(owner._logs[value['handle']].read_text('utf8'))
            views.append(value)
        assert expand(views[1])==views[0]
        assert byte_size(views[1])<=byte_size(views[0])
        if category=='Template':
            assert views[1]==views[0] and views[1]['values'][1][1]==.315
            assert views[1]['values'][1][2:]==[None,None,None]
        if category=='Debugging':assert views[1]['encoding']==ENCODING
        assert hashlib.sha256(source.read_bytes()).hexdigest()==before
    finally:
        for owner in owners:owner.close()
