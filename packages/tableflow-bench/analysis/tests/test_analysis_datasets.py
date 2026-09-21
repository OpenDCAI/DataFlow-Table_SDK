import asyncio
import hashlib
import json

import pandas as pd
import pytest

from tableflow.analysis.tools.datasets import DatasetSession
from tableflow.analysis.tools import insight_tools
from tableflow.core.data_loader import TableReadError, list_sheets, load_table, read_table


def tools_for(monkeypatch, root):
    monkeypatch.setattr(insight_tools, "create_sdk_mcp_server", lambda **kwargs: {item.name: item for item in kwargs["tools"]})
    return insight_tools.build_insight_mcp_server(workspace_root=root)


def invoke(tools, name, args):
    result = asyncio.run(tools[name].handler(args))
    assert not result.get("is_error"), result
    return json.loads(result["content"][0]["text"])


def test_explicit_encoding_and_separator_never_guess_or_change_source(tmp_path):
    path = tmp_path / "data.csv"
    path.write_bytes("city;value\n\u5317\u4eac;2\n\u4e0a\u6d77;3\n".encode("gb18030"))
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    with pytest.raises(TableReadError, match="specify encoding"):
        read_table(path)
    frame = read_table(path, encoding="gb18030", separator=";")
    assert frame["value"].sum() == 5
    assert frame.attrs["tableflow_source"]["encoding"] == "gb18030"
    assert frame.attrs["tableflow_source"]["rows_dropped"] == 0
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before


def test_bad_csv_does_not_silently_infer_index_or_skip_rows(tmp_path):
    path = tmp_path / "bad.csv"
    path.write_text("a,b\n1,2,3\n4,5,6\n")
    with pytest.raises(TableReadError, match="no rows were skipped"):
        read_table(path)
    path.write_text("a,a\n1,2\n")
    with pytest.raises(TableReadError, match="duplicate CSV header"):
        read_table(path)


def test_quoted_newlines_and_nondefault_header(tmp_path):
    path = tmp_path / "data.csv"
    path.write_text('preamble\na,b\n"two\nlines",2\nx,3\n')
    frame = read_table(path, header_row=1)
    assert len(frame) == 2
    assert frame.iloc[0, 0] == "two\nlines"
    assert frame.attrs["tableflow_source"]["rows_read"] == 2


def test_excel_sheet_discovery_numeric_names_and_indexes(tmp_path):
    path = tmp_path / "book.xlsx"
    with pd.ExcelWriter(path) as writer:
        pd.DataFrame({"value": [999]}).to_excel(writer, sheet_name="intro", index=False)
        pd.DataFrame({"value": [10, 20]}).to_excel(writer, sheet_name="0", index=False)
    assert list_sheets(path) == ["intro", "0"]
    assert read_table(path, sheet="0")["value"].sum() == 30
    assert read_table(path, sheet=0)["value"].sum() == 999
    assert read_table(path, sheet="1")["value"].sum() == 30
    with pytest.raises(TableReadError, match="not found"):
        read_table(path, sheet="missing")
    # Existing visualization/public callers retain the legacy loader behavior.
    assert load_table(path)["value"].sum() == 999


def test_mcp_sheet_filter_aggregate_reuses_full_snapshot(monkeypatch, tmp_path):
    path = tmp_path / "book.xlsx"
    with pd.ExcelWriter(path) as writer:
        pd.DataFrame({"region": ["west"], "value": [9999]}).to_excel(writer, sheet_name="intro", index=False)
        pd.DataFrame({"region": ["west", "west", "east"], "value": [10, 20, 500]}).to_excel(writer, sheet_name="data", index=False)
    tools = tools_for(monkeypatch, tmp_path)
    assert invoke(tools, "list_sheets", {"path": "book.xlsx"})["sheets"] == ["intro", "data"]
    opened = invoke(tools, "describe_table", {"path": "book.xlsx", "sheet": "data"})
    filtered = invoke(tools, "pandas_query", {"path": opened["dataset_id"], "expr": "region == 'west'", "limit": 1})
    assert filtered["rows_matched"] == 2 and len(filtered["rows"]) == 1
    assert filtered["truncated"] is True
    result = invoke(tools, "groupby_agg", {"path": filtered["dataset_id"], "by": "region", "value": "value", "agg": "sum"})
    assert result["rows"][0]["sum_value"] == 30
    assert result["rows_input"] == 2
    assert result["source"]["sheet"] == "data"
    assert result["lineage"][-1]["rows_output"] == 2
    original = invoke(tools, "groupby_agg", {"path": opened["dataset_id"], "by": "region", "value": "value", "agg": "sum"})
    assert original["rows_input"] == 3


def test_handles_are_isolated_between_servers(monkeypatch, tmp_path):
    (tmp_path / "data.csv").write_text("x\n1\n2\n")
    first = tools_for(monkeypatch, tmp_path)
    second = tools_for(monkeypatch, tmp_path)
    handle = invoke(first, "describe_table", {"path": "data.csv"})["dataset_id"]
    result = asyncio.run(second["describe_table"].handler({"path": handle}))
    assert result["is_error"] is True and result["isError"] is True
    assert "unknown dataset handle" in result["content"][0]["text"]


def test_changed_source_does_not_mutate_opened_handle(tmp_path):
    path = tmp_path / "data.csv"
    path.write_text("x\n1\n2\n")
    session = DatasetSession(tmp_path)
    opened = session.load({"path": "data.csv"})
    path.write_text("x\n100\n200\n300\n")
    assert session.load({"path": opened.handle}).frame["x"].sum() == 3
    with pytest.raises(TableReadError, match="source changed"):
        session.load({"path": "data.csv"})
    with pytest.raises(TableReadError, match="already fixes read options"):
        session.load({"path": opened.handle, "encoding": "utf-8"})


def test_views_cache_and_budget_fail_without_corrupting_session(tmp_path):
    (tmp_path / "data.csv").write_text("x\n1\n2\n")
    session = DatasetSession(tmp_path, max_handles=2)
    base = session.load({"path": "data.csv"})
    one = session.view(base, where="x == 1")
    assert session.view(base, where="x == 1").handle == one.handle
    with pytest.raises(TableReadError, match="budget"):
        session.view(base, where="x == 2")
    assert session.load({"path": base.handle}).frame["x"].sum() == 3


def test_workspace_escape_and_symlink_are_rejected(tmp_path):
    root = tmp_path / "analysis"
    root.mkdir()
    secret = tmp_path / "outside.csv"
    secret.write_text("x\n9\n")
    (root / "link.csv").symlink_to(secret)
    session = DatasetSession(root)
    for path in (str(secret), "../outside.csv", "link.csv"):
        with pytest.raises(TableReadError, match="outside"):
            session.load({"path": path})


def test_large_preview_bounded_but_aggregate_has_all_rows(monkeypatch, tmp_path):
    pd.DataFrame({"group": ["a"] * 2000, "value": list(range(2000)), "text": ["x" * 100] * 2000}).to_csv(tmp_path / "large.csv", index=False)
    tools = tools_for(monkeypatch, tmp_path)
    preview = invoke(tools, "pandas_query", {"path": "large.csv", "limit": 50000})
    assert preview["rows_matched"] == 2000 and preview["truncated"] is True
    assert len(json.dumps(preview).encode()) <= 32768
    aggregated = invoke(tools, "groupby_agg", {"path": preview["dataset_id"], "by": "group", "value": "value"})
    assert aggregated["rows"][0]["sum_value"] == sum(range(2000))


def test_missing_requested_columns_are_errors_and_false_sort_is_false(monkeypatch, tmp_path):
    (tmp_path / "data.csv").write_text("x\n1\n3\n2\n")
    tools = tools_for(monkeypatch, tmp_path)
    result = asyncio.run(tools["pandas_query"].handler({"path": "data.csv", "columns": "missing"}))
    assert result["is_error"]
    top = invoke(tools, "topk", {"path": "data.csv", "column": "x", "k": 1, "ascending": "false"})
    assert top["rows"][0]["x"] == 3


def test_tsv_discovered_and_sheet_tool_reaches_all_allowlists(tmp_path):
    from tableflow.analysis.utils.data_reader import list_inputs
    from tableflow.analysis.config import RunConfig
    from tableflow.analysis.routing import plan_analysis
    from tableflow.analysis.agents.subagents import build_subagents

    (tmp_path / "data.tsv").write_text("x\ty\n1\t2\n")
    inputs = list_inputs(str(tmp_path))
    assert inputs[0].category == "tabular"
    assert read_table(inputs[0].path)["y"].sum() == 2
    cfg = RunConfig()
    route = plan_analysis("mean", [inputs[0].to_dict()])
    name = "mcp__insight__list_sheets"
    assert name in route.allowed_tools and name in cfg.allowed_tools
    assert name in build_subagents(cfg)["source_analyst"].tools


def test_real_mcp_transport_validates_optional_args_and_preserves_error_flag(tmp_path):
    from mcp import types

    (tmp_path / "data.csv").write_text("g,v\na,1\na,2\nb,4\n")
    server = insight_tools.build_insight_mcp_server(workspace_root=tmp_path)["instance"]

    async def run():
        handler = server.request_handlers[types.CallToolRequest]
        async def call(name, arguments):
            response = await handler(types.CallToolRequest(method="tools/call", params=types.CallToolRequestParams(name=name, arguments=arguments)))
            return response.root
        opened = await call("describe_table", {"path": "data.csv"})
        assert opened.isError is False
        handle = json.loads(opened.content[0].text)["dataset_id"]
        result = await call("groupby_agg", {"path": handle, "by": "g", "value": "v", "where": "g == 'a'"})
        assert result.isError is False
        assert json.loads(result.content[0].text)["rows"][0]["sum_v"] == 3
        failed = await call("groupby_agg", {"path": handle, "by": "g", "value": "v", "agg": "unsupported"})
        assert failed.isError is True
    asyncio.run(run())


def test_same_column_group_count_and_unrounded_correlation(monkeypatch, tmp_path):
    frame = pd.DataFrame({"g": [1, 1, 2, 2], "x": [1, 2, 3, 4], "y": [2.01, 3.001, 6.991, 8.999]})
    frame.to_csv(tmp_path / "data.csv", index=False)
    tools = tools_for(monkeypatch, tmp_path)
    groups = invoke(tools, "groupby_agg", {"path": "data.csv", "by": "g", "value": "g", "agg": "count"})
    assert groups["rows"][0] == {"g": 1, "count_g": 2}
    correlated = invoke(tools, "corr", {"path": "data.csv", "columns": "x,y"})
    assert correlated["matrix"][0][1] == pytest.approx(frame[["x", "y"]].corr().iloc[0, 1], abs=1e-12)


def test_memory_budget_and_metadata_are_isolated(tmp_path):
    (tmp_path / "data.csv").write_text("x\n1\n2\n")
    with pytest.raises(TableReadError, match="budget"):
        DatasetSession(tmp_path, max_bytes=20).load({"path": "data.csv"})
    session = DatasetSession(tmp_path)
    dataset = session.load({"path": "data.csv"})
    metadata = dataset.metadata()
    metadata["source"]["rows_read"] = 0
    assert dataset.source["rows_read"] == 2


def test_stateful_provenance_never_claims_generic_file_replay():
    from tableflow.analysis.agents.orchestrator import _provenance_tool_input, _reproducible_code
    inputs = _provenance_tool_input({"path": "dataset://abc"})
    assert inputs["path"] == "dataset://abc"
    assert _reproducible_code("mcp__insight__groupby_agg", inputs) == ""
    assert _reproducible_code("mcp__insight__describe_table", {"path": "book.xlsx", "sheet": "data"}) == ""
