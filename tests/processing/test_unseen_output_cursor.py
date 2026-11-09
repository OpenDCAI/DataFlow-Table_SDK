import json
from types import SimpleNamespace

import pytest
from tableflow.processing.runtime.swe_workspace import WorkspaceOwner, WorkspaceRequestError, STDOUT_WINDOW_CHARS, digest
from test_interaction_projection import owner


@pytest.mark.parametrize('size',[0,9999,10000,10001,10798,20000,28248,30000,70001])
def test_stdout_continuation_returns_only_unseen_middle(owner,tmp_path,size):
    text=('中🙂\r\nZ'*((size+4)//5))[:size];folder=tmp_path/'logs';folder.mkdir()
    (folder/'stdout.log').write_text(text,encoding='utf8',newline='')
    (folder/'stderr.log').write_text('warning',encoding='utf8')
    before=digest(folder/'stdout.log');result=owner._capture_receipt(SimpleNamespace(returncode=7),folder)['execution']
    assert result['ok'] is False and result['returncode']==7 and result['stderr']=='warning'
    if size<=STDOUT_WINDOW_CHARS:
        assert result['stdout']==text and 'stdout_continuation' not in result;return
    continuation=result['stdout_continuation'];cursor=continuation['next_cursor'];pages=[]
    while cursor:
        page=owner.observe(cursor=cursor);pages.append(page['text']);cursor=page['next_cursor']
    assert ''.join(pages)==text[5000:-5000]
    assert before==digest(folder/'stdout.log')
    assert owner.observe(cursor=continuation['next_cursor'],offset=9000,limit=2000)['text']==text[9000:11000]
    assert owner.observe(cursor=continuation['handle']+':0',limit=20)['text']==text[:20]
    assert owner.observe(cursor=continuation['next_cursor'],find='中')['characters']==len(text)


def test_native_and_value_snapshot_continuation_skips_visible_tail(owner):
    value={'status':'available','value_source':'saved','regions':[{'sheet':'S','values':[['x'*25000]]}]}
    result=owner._snapshot_delivery(value);cursor=result['next_cursor'];seen=[]
    while cursor:
        page=owner.observe(cursor=cursor,limit=1700);seen.append(page['text']);cursor=page['next_cursor']
    saved=owner._logs[result['handle']].read_text(encoding='utf8')
    assert ''.join(seen)==saved[5000:-5000]
    assert json.loads(saved)['regions']==value['regions']


@pytest.mark.parametrize('suffix',['-1:20','20:19','a:20','1:2:3'])
def test_invalid_bounded_cursor_is_explicit(owner,tmp_path,suffix):
    path=tmp_path/'text';path.write_text('abcdef');owner._logs['log_test']=path
    with pytest.raises(WorkspaceRequestError):owner.observe(cursor='log_test:'+suffix)


def test_bounded_cursor_survives_existing_workspace_checkpoint(tmp_path):
    from tableflow.processing import ProcessingTask
    task=ProcessingTask('Read logs.',[],tmp_path/'delivery')
    first=WorkspaceOwner(task,tmp_path/'first',native_enabled=False)
    try:
        folder=first.private/'capture';folder.mkdir()
        text='head'+('中🙂'*15000)+'tail'
        (folder/'stdout.log').write_text(text,encoding='utf8');(folder/'stderr.log').write_text('',encoding='utf8')
        result=first._capture_receipt(SimpleNamespace(returncode=0),folder)['execution']
        first.save_recovery_state()
    finally:first.close()
    restored=WorkspaceOwner(task,tmp_path/'second',native_enabled=False)
    try:
        restored.restore_recovery_state(first.run_dir)
        assert restored.observe(cursor=result['stdout_continuation']['next_cursor'])['text']==text[5000:15000]
    finally:restored.close()


def test_offset_beyond_end_stops_at_eof(owner,tmp_path):
    path=tmp_path/'short.log';path.write_text('abc');owner._logs['log_short']=path
    result=owner.observe(cursor='log_short',offset=10**15)
    assert result['text']=='' and result['next_cursor'] is None


def test_stderr_tail_continuation_reads_unseen_head(owner,tmp_path):
    folder=tmp_path/'capture';folder.mkdir();text='error\r\n'+('中🙂'*10000)
    (folder/'stdout.log').write_text('ok',encoding='utf8')
    (folder/'stderr.log').write_text(text,encoding='utf8',newline='')
    result=owner._capture_receipt(SimpleNamespace(returncode=1),folder)['execution']
    assert result['stderr']==text[-3500:] and result['returncode']==1 and not result['ok']
    cursor=result['stderr_continuation']['next_cursor'];parts=[]
    while cursor:
        page=owner.observe(cursor=cursor);parts.append(page['text']);cursor=page['next_cursor']
    assert ''.join(parts)==text[:-3500]
