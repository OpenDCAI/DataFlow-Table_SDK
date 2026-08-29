import asyncio
import json

import pandas as pd

from tableflow_bench.analysis.runner import _task_folder
from tableflow.analysis.insight_entry import _relevant_columns, _should_upgrade
from tableflow.analysis.routing import plan_analysis
from tableflow.analysis.tools.insight_tools import _bounded_rows, groupby_agg
from tableflow.core.data_loader import list_sheets, load_table


def _tool_json(result):
    return json.loads(result["content"][0]["text"])


def test_delimited_loader_handles_gb18030(tmp_path):
    path = tmp_path / "table.csv"
    path.write_bytes("城市,数值\n北京,1\n".encode("gb18030"))

    frame = load_table(path)

    assert frame is not None
    assert frame.to_dict(orient="records") == [{"城市": "北京", "数值": 1}]
    assert frame.attrs["tableflow_load"]["encoding"] == "gb18030"


def test_excel_sheet_discovery_and_selection(tmp_path):
    path = tmp_path / "book.xlsx"
    with pd.ExcelWriter(path) as writer:
        pd.DataFrame({"metadata": ["ignore"]}).to_excel(writer, sheet_name="metadata", index=False)
        pd.DataFrame({"value": [3, 4]}).to_excel(writer, sheet_name="Data", index=False)

    assert list_sheets(path) == ["metadata", "Data"]
    frame = load_table(path, sheet="Data")
    assert frame is not None
    assert frame["value"].tolist() == [3, 4]


def test_groupby_filter_is_applied_before_aggregation(tmp_path):
    path = tmp_path / "table.csv"
    pd.DataFrame(
        {"group": ["a", "a", "b"], "kind": ["keep", "drop", "keep"], "value": [2, 100, 3]}
    ).to_csv(path, index=False)

    result = asyncio.run(
        groupby_agg.handler(
            {"path": str(path), "by": "group", "value": "value", "agg": "sum", "where": "kind == 'keep'"}
        )
    )
    payload = _tool_json(result)

    assert payload["rows_filtered"] == 2
    assert {row["group"]: row["sum_value"] for row in payload["rows"]} == {"a": "2", "b": "3"}


def test_tool_rows_are_bounded_for_large_query_responses():
    frame = pd.DataFrame({"value": ["x" * 100_000] * 10})

    rows, truncated = _bounded_rows(frame, 10)

    assert truncated
    assert len(rows) < 10


def test_analysis_route_and_column_matching_are_generic():
    route = plan_analysis("Examine the value by category", [{"category": "tabular", "path": "x.csv"}])
    assert route.execution_mode == "standard"
    assert _should_upgrade(route, "no_evidence")
    assert _relevant_columns("What is the value from January?", ["From", "value", "January"]) == ["value", "January"]


def test_runner_does_not_fuzzy_match_unrelated_files(tmp_path):
    english = tmp_path / "TeleTableBench" / "data" / "English"
    (english / "unrelated").mkdir(parents=True)
    (english / "unrelated" / "train.csv").write_text("x\n1\n", encoding="utf-8")

    output = _task_folder(
        tmp_path,
        {"language": "en", "index": 4, "file_path": "./missing/table", "question": "analyze training"},
        tmp_path / "work",
    )

    assert output.name == "en-4"
    assert list(output.iterdir()) == []


def test_runner_stages_all_files_and_namespaces_language(tmp_path):
    source = tmp_path / "TeleTableBench" / "data" / "English" / "domain" / "table"
    source.mkdir(parents=True)
    for index in range(9):
        (source / f"part_{index}.csv").write_text(f"x\n{index}\n", encoding="utf-8")

    output = _task_folder(tmp_path, {"language": "en", "index": 8, "file_path": "./domain/table"}, tmp_path / "work")

    assert output.name == "en-8"
    assert len(list(output.glob("*.csv"))) == 9
