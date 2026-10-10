"""Exercise the published MCP surface, not only helper normalizers."""
import asyncio
import json

from jsonschema import validate
import pytest
from mcp.types import CallToolRequestParams, PaginatedRequestParams
from openpyxl import Workbook

from tableflow.processing.tools.processing_tools import build_processing_mcp_server
from tableflow.processing.tools.tool_surface import query_arguments, unify_continuations
from tableflow.processing.tools.tool_surface import QUERY_REGISTRY
from tableflow.processing.runtime.observation_contract import normalize_observe_requests, unqualify_address
from tableflow.processing.runtime.workbook_operations import normalize_operation_addresses
from tableflow.processing.runtime.workbook_contract import WorkbookProtocolError
from tableflow.processing.runtime.config import DEFAULT_ALLOWED_TOOLS
from tableflow.processing.prompts.system_prompts import ORCHESTRATOR_SYSTEM
from test_observation_contract import _FakeCandidateSession, _make_book


def invoke(server, tool_name, **args):
    reply = asyncio.run(server['instance']._request_handlers['tools/call'].handler(
        None, CallToolRequestParams(name=tool_name, arguments=args)))
    return json.loads(reply.content[0].text)


def test_surface_and_help_do_not_open_excel(tmp_path):
    server = build_processing_mcp_server(tmp_path, tool_surface='unified')
    listed = asyncio.run(server['instance']._request_handlers['tools/list'].handler(None, PaginatedRequestParams()))
    names = {tool.name for tool in listed.tools}
    assert names == {'inspect_table','processing_help','investigate_python','execute_candidate','apply_cell_patch','read_observation'}
    assert all('mcp__table_processing__'+name in DEFAULT_ALLOWED_TOOLS for name in names)
    assert invoke(server, 'processing_help', topic='native', name='pivot')['usage']
    assert 'read' in invoke(server, 'processing_help', topic='native')['methods']
    assert invoke(server, 'processing_help', topic='query', name='search')['parameters']
    planning_help = invoke(server, 'processing_help', topic='planning')
    assert 'error' not in planning_help
    assert planning_help['task_contract']['type'] == 'object'
    assert planning_help['non_delivery']['unsupported']
    candidate = next(tool for tool in listed.tools if tool.name == 'execute_candidate')
    assert 'base_candidate_id' not in candidate.input_schema['properties']
    assert 'watch_cells' not in candidate.input_schema['properties']
    assert 'task_contract' not in candidate.input_schema['properties'] or (
        'write_targets' not in json.dumps(candidate.input_schema['properties']['task_contract'])
    )
    planning = invoke(server, 'processing_help', topic='planning')
    assert planning['task_contract']['properties']['write_targets']['items']['properties']['range']
    assert 'coverage checklist' in ORCHESTRATOR_SYSTEM
    assert 'Never read evaluator' in ORCHESTRATOR_SYSTEM


def test_default_model_surface_does_not_expand_per_query_schema(tmp_path):
    server = build_processing_mcp_server(tmp_path, tool_surface="unified")
    listed = asyncio.run(
        server["instance"]
        ._request_handlers["tools/list"]
        .handler(None, PaginatedRequestParams())
    )
    encoded = json.dumps(
        [tool.model_dump(mode="json") for tool in listed.tools],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    inspect_schema = next(
        tool.input_schema for tool in listed.tools if tool.name == "inspect_table"
    )
    # The exact per-kind schemas remain available from processing_help; the
    # default surface must not inline them once per kind and once per batch
    # shorthand.  This bound is intentionally above the current measured
    # value but below the pre-fix 41,622-character surface.
    total = len(encoded) + len(ORCHESTRATOR_SYSTEM)
    assert len(json.dumps(inspect_schema, ensure_ascii=False)) < 4_000
    assert total < 32_000
    assert '"task_contract": {' not in ORCHESTRATOR_SYSTEM
    assert '"task_formula_graph": null' not in ORCHESTRATOR_SYSTEM
    assert '"self_checks"' not in ORCHESTRATOR_SYSTEM


def test_compact_cells_shape_requires_explicit_sheet_for_object_entries(tmp_path):
    server = build_processing_mcp_server(tmp_path, tool_surface="unified")
    listed = asyncio.run(
        server["instance"]
        ._request_handlers["tools/list"]
        .handler(None, PaginatedRequestParams())
    )
    inspect_schema = next(
        tool.input_schema for tool in listed.tools if tool.name == "inspect_table"
    )
    request_array = next(
        branch
        for branch in inspect_schema["properties"]["requests"]["anyOf"]
        if branch.get("type") == "array"
    )
    compact = request_array["items"]["anyOf"][0]
    cells_object = compact["properties"]["cells"]["items"]["anyOf"][1]
    assert cells_object["required"] == ["sheet", "cell"]


def test_every_registered_query_example_validates_and_maps():
    for kind, definition in QUERY_REGISTRY.items():
        validate(definition["example"], definition["schema"])
        reader, calls = query_arguments(definition["example"], {})
        assert reader == definition["reader"]
        assert calls
    reader, calls = query_arguments(
        QUERY_REGISTRY["dependencies"]["example"], {}
    )
    assert reader == "trace_workbook_dependencies"
    assert calls[0]["cells"] == [{"sheet": "Model", "cell": "B2"}]


def test_query_batch_and_partial_errors(tmp_path):
    _make_book(tmp_path/'input.xlsx')
    server = build_processing_mcp_server(tmp_path, tool_surface='unified')
    requests = [
        {'kind':'sheet','sheet':'Model'},
        {'kind':'ranges','ranges':[{'sheet':'Model','range':"'Model'!A1:B1",'fields':['value','formula']}]},
        {'kind':'cells','sheet':'Model','cells':['Other!A1']},
        {'kind':'search','queries':['A1'],'include_formulas':True},
    ]
    result = invoke(server,'inspect_table',path='input.xlsx',requests=requests)['observations']
    assert result[0]['results'][0]['returned_range']
    assert next(c for c in result[1]['results'][0]['ranges'][0]['cell_facts'] if c['cell']=='B1')['formula']=='=A1*2'
    assert 'style_catalog' not in result[1]['results'][0]['ranges'][0]
    assert result[2]['status']=='invalid_request'
    assert result[3]['status']=='returned'


def test_candidate_observe_same_grammar_no_reexecution(tmp_path):
    path = _make_book(tmp_path/'output.xlsx')
    session = _FakeCandidateSession(path)
    server = build_processing_mcp_server(tmp_path, candidate_probe_session=session, tool_surface='unified')
    query = {'kind':'ranges','artifact_name':'output.xlsx','ranges':[{'sheet':'Model','range':'A1:B1'}]}
    receipt = invoke(server,'execute_candidate',script="print('synthetic')",observe=[query,{'kind':'typo'}])
    assert receipt['accepted'] is True
    assert receipt['observations'][0]['results'][0]['ranges'][0]['returned_range']=='A1:B1'
    assert receipt['observations'][1]['status']=='invalid_request'
    assert session.execute_count==1
    again = invoke(server,'inspect_table',candidate_id=receipt['candidate_id'],requests=query)
    assert again['observations'][0]['results']==receipt['observations'][0]['results']
    assert session.execute_count==1


def test_target_conflicts_never_fall_back():
    with pytest.raises(ValueError, match='conflicts'):
        query_arguments({'kind':'workbook','candidate_id':'old'},{'candidate_id':'new'})
    with pytest.raises(ValueError, match='not both'):
        query_arguments({'kind':'workbook','path':'input.xlsx'},{'candidate_id':'new'})
    with pytest.raises(ValueError, match='investigate_python'):
        query_arguments({'kind':'table'},{'candidate_id':'new'})


def test_twenty_cells_chunk_without_dropping():
    _, calls = query_arguments({'kind':'cells','sheet':'Model','cells':[f'A{i}' for i in range(1,21)]},{})
    assert [len(c['cells']) for c in calls]==[16,4]


def test_continuation_remains_callable():
    old = {'tool':'inspect_ranges','arguments':{'candidate_id':'c1','ranges':[{'sheet':'Model','range':'A1:B1'}]}}
    new = unify_continuations(old)
    name, calls = query_arguments(new['arguments']['requests'][0],{'candidate_id':'c1'})
    assert name=='inspect_ranges' and calls[0]['candidate_id']=='c1'
    assert new['tool']=='inspect_table'


@pytest.mark.parametrize('sheet,address,expected',[
    ('Model',"'Model'!$A$1:$B$2",'$A$1:$B$2'),
    ("Bob's ! sheet", "'Bob''s ! sheet'!A1",'A1'),
])
def test_address_qualification(sheet,address,expected):
    assert unqualify_address(address,sheet)==expected
    for method, params, key in [('write',{'sheet':sheet,'address':address},'address'),
        ('copy_range',{'to_sheet':sheet,'to_address':address},'to_address'),
        ('pivot',{'source_sheet':sheet,'source_range':address},'source_range')]:
        assert normalize_operation_addresses(method,params)[key]==expected
    chart=normalize_operation_addresses('chart',{'series':[{'sheet':sheet,'x':address,'y':address}]})
    assert chart['series'][0]['x']==expected


def test_conflicting_native_address_is_actionable_preflight():
    with pytest.raises(WorkbookProtocolError,match=r'series\[0\].x'):
        normalize_operation_addresses('chart',{'series':[{'sheet':'Model','x':'Other!A1','y':'A2'}]})
    with pytest.raises(ValueError):
        unqualify_address("'[other.xlsx]Model'!A1",'Model')


def test_single_request_and_explicit_range_list_agree():
    requests,error=normalize_observe_requests({'kind':'ranges','ranges':[{'sheet':'Model','range':'A1:B2'}]})
    assert error is None and requests[0]['ranges']==['A1:B2']


@pytest.mark.integration
def test_real_qualified_native_addresses_through_service(tmp_path):
    from openpyxl import load_workbook
    from tableflow.processing.sandbox.python_runner import run_solution_script
    workspace, output = tmp_path/'in', tmp_path/'out'
    workspace.mkdir(); output.mkdir()
    book = Workbook(); book.active.title = "Bob's sheet"
    for row in [('X','Y'), (1,10), (2,20)]:
        book.active.append(row)
    book.save(workspace/'input.xlsx'); book.close()
    script = tmp_path/'candidate.py'
    script.write_text('''import argparse
from tableflow_workbook import open_workbook
p=argparse.ArgumentParser();p.add_argument('--input');p.add_argument('--output_path_dir');p.parse_args()
with open_workbook('input.xlsx','output.xlsx') as w:
    w.write("Bob's sheet", "'Bob''s sheet'!D1", 42)
    assert w.read("Bob's sheet", "'Bob''s sheet'!D1")==[[42]]
    try:
        w.write("Bob's sheet", "Other!D1", 99)
    except Exception as e:
        assert 'conflicts' in str(e)
    else:
        raise AssertionError('conflicting sheet accepted')
    w.chart("Bob's sheet",'C','bar',[{'sheet':"Bob's sheet",'x':"'Bob''s sheet'!A2:A3",'y':"'Bob''s sheet'!B2:B3"}])
''',encoding='utf8')
    result = run_solution_script(script_path=script,input_dir=workspace,output_dir=output,
        timeout_sec=120,workbook_recalculation_mode='auto')
    assert result.ok,(result.stdout,result.stderr)
    book=load_workbook(output/'output.xlsx')
    assert book["Bob's sheet"]['D1'].value==42
    assert len(book["Bob's sheet"]._charts)==1
    book.close()
