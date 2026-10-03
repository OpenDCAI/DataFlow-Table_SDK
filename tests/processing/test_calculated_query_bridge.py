"""Public queries share execution evidence; no model calls or Excel required."""
import asyncio
import json
import zipfile

import pytest
from mcp.types import CallToolRequestParams
from openpyxl import Workbook

from tableflow.processing.runtime.candidate_probe import CandidateProbeSession
from tableflow.processing.tools.processing_tools import build_processing_mcp_server


def make_book(path, formula="=1+1", cache=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    book=Workbook()
    book.active.title="Data"
    book.active["A1"]=formula
    book.active["B1"]=7
    book.save(path)
    book.close()
    if cache is not None:
        with zipfile.ZipFile(path) as source:
            parts=[(info,source.read(info.filename)) for info in source.infolist()]
        with zipfile.ZipFile(path,"w") as target:
            for info,data in parts:
                if info.filename=="xl/worksheets/sheet1.xml":
                    data=data.replace(b"<v></v>",f"<v>{cache}</v>".encode())
                target.writestr(info,data)
    return path


def setup_session(tmp_path):
    workspace=tmp_path/"input"
    workspace.mkdir()
    session=CandidateProbeSession(workspace_root=workspace,probe_root=tmp_path/"private")
    raw=make_book(session.probe_root/"p1/o/output.xlsx")
    derived=make_book(session.probe_root/"p1/r/calc.xlsx",cache=2)
    session.executions.append({"candidate_id":"candidate_1","probe_dir":str(raw.parent.parent),
                               "artifacts":[{"name":"output.xlsx","readable":True}]})
    server=build_processing_mcp_server(workspace,candidate_probe_session=session,tool_surface="core")
    # Registration happens after the server is built, as in actual execution.
    return session,server,raw,derived


def query(server,kind):
    request={"kind":kind,"sheet":"Data","fields":["value","formula"]}
    request.update({"cells":["Data!A1"]} if kind=="cells" else {"ranges":["A1:B1"]})
    result=asyncio.run(server["instance"]._request_handlers["tools/call"].handler(None,
        CallToolRequestParams(name="inspect_table",arguments={"candidate_id":"candidate_1","requests":[request]})))
    return json.loads(result.content[0].text)


def facts(value):
    if isinstance(value,dict):
        if value.get("cell")=="A1" and "formula" in value:
            yield value
        for item in value.values():
            yield from facts(item)
    elif isinstance(value,list):
        for item in value:
            yield from facts(item)


@pytest.mark.parametrize("kind",["cells","ranges"])
def test_public_query_sees_newly_registered_calculation(tmp_path,kind):
    session,server,raw,derived=setup_session(tmp_path)
    before=raw.read_bytes()
    initial=list(facts(query(server,kind)))
    assert initial and initial[0]["value_available"] is False
    session.workbook_evidence_store.register_calculated_copy(raw,derived)
    actual=list(facts(query(server,kind)))
    assert actual and actual[0]["value"]==2,actual
    assert actual[0]["value_available"] is True
    assert actual[0]["formula"]=="=1+1"
    assert raw.read_bytes()==before


@pytest.mark.parametrize("mutation",["raw","derived"])
def test_public_query_does_not_reuse_modified_version(tmp_path,mutation):
    session,server,raw,derived=setup_session(tmp_path)
    session.workbook_evidence_store.register_calculated_copy(raw,derived)
    assert list(facts(query(server,"cells")))[0]["value"]==2
    make_book(raw if mutation=="raw" else derived,formula="=4+5")
    actual=list(facts(query(server,"cells")))[0]
    assert actual["value_available"] is False,actual


def test_other_session_does_not_inherit_calculation(tmp_path):
    session,server,raw,derived=setup_session(tmp_path)
    session.workbook_evidence_store.register_calculated_copy(raw,derived)
    other=CandidateProbeSession(workspace_root=session.workspace_root,probe_root=session.probe_root)
    other.executions=list(session.executions)
    separate=build_processing_mcp_server(other.workspace_root,candidate_probe_session=other,tool_surface="core")
    assert list(facts(query(separate,"cells")))[0]["value_available"] is False


def test_python_investigation_reads_the_same_calculated_candidate(tmp_path):
    session,server,raw,derived=setup_session(tmp_path)
    session.workbook_evidence_store.register_calculated_copy(raw,derived)
    code=("import json\nfrom tableflow_task import facts\n"
          "print(json.dumps(facts.range(file='output.xlsx', sheet='Data', a1='A1', fields=['value','formula'])))")
    result=asyncio.run(server['instance']._request_handlers['tools/call'].handler(None,
        CallToolRequestParams(name='run_python',arguments={'mode':'inspect','candidate_id':'candidate_1','code':code})))
    payload=json.loads(result.content[0].text)
    receipt=payload.get('receipt',payload)
    assert receipt['status']=='completed',receipt
    observed=json.loads(receipt['stdout'])
    actual=list(facts(observed))
    assert actual and actual[0]['value']==2,observed
    assert receipt['candidate_created'] is False


def test_another_candidate_never_inherits_first_candidates_values(tmp_path):
    session,server,raw,derived=setup_session(tmp_path)
    session.workbook_evidence_store.register_calculated_copy(raw,derived)
    other=make_book(session.probe_root/'p2/o/output.xlsx',formula='=7+8')
    session.executions.append({'candidate_id':'candidate_2','probe_dir':str(other.parent.parent),
                              'artifacts':[{'name':'output.xlsx','readable':True}]})
    result=asyncio.run(server['instance']._request_handlers['tools/call'].handler(None,
        CallToolRequestParams(name='inspect_table',arguments={'candidate_id':'candidate_2',
            'requests':[{'kind':'cells','sheet':'Data','cells':['A1'],'fields':['value','formula']}]})))
    actual=list(facts(json.loads(result.content[0].text)))[0]
    assert actual['formula']=='=7+8'
    assert actual['value_available'] is False
    assert list(facts(query(server,'cells')))[0]['value']==2
