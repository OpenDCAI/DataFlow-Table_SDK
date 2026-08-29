import asyncio
import sys
from types import SimpleNamespace

import pandas as pd

from tableflow_bench.visualization.materialize import materialize_task, task_question
from tableflow_bench.visualization import runner
from tableflow_bench.visualization.scorer import _semantic_scores


def test_viseval_question_uses_natural_language_query():
    task = {"nl_queries": ["Show revenue by month."]}
    assert task_question(task) == "Show revenue by month."


def test_materialize_task_exposes_query_result_first(tmp_path):
    db = tmp_path / "viseval_dataset" / "visEval_dataset" / "databases" / "demo"
    db.mkdir(parents=True)
    pd.DataFrame({"category": ["a", "b"], "value": [2, 3]}).to_csv(db / "items.csv", index=False)
    task = {
        "task_id": "demo",
        "db_id": "demo",
        "vis_query": {"data_part": {"sql_part": "SELECT category, value FROM items", "binning": ""}},
    }
    folder, files = materialize_task(tmp_path, task, tmp_path / "task")
    assert folder == tmp_path / "task"
    assert files[0].name == "query_result.csv"
    result = pd.read_csv(files[0])
    assert list(result.columns) == ["category", "value"]
    assert result.to_dict(orient="records") == [{"category": "a", "value": 2}, {"category": "b", "value": 3}]


def test_semantic_score_accepts_derived_count():
    artifact = {"spec": {"chart_type": "bar", "x": "label", "y": None}}
    task = {"chart": "Bar", "vis_obj": {"x_name": "label", "y_name": "COUNT(*)"}}
    scores = _semantic_scores(artifact, task)
    assert scores == {"chart_type_match": 1, "x_match": 1, "y_match": 1, "semantic_score": 1.0}


def test_external_invalid_plan_does_not_use_rule_fallback(tmp_path, monkeypatch):
    table = tmp_path / "table.csv"
    pd.DataFrame({"label": ["a"], "value": [1]}).to_csv(table, index=False)
    monkeypatch.setattr(runner, "run_headless_cli", lambda *args, **kwargs: {"parsed": {}, "usage": {}, "failure_type": None})

    artifact, _, _, failure = runner._external(
        "codex",
        {"question": "Plot value by label"},
        tmp_path,
        tmp_path / "artifact",
        "gpt-5.6-terra",
        {"CODEX_PROXY_PORT": "1234"},
        "viseval/codex/model/task/1",
    )

    assert artifact is None
    assert failure == "tool_error"


def test_core_planner_disables_all_sdk_tools_and_skills(monkeypatch):
    from tableflow.visualization import conversation

    captured = {}

    class Options:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    async def query(**_kwargs):
        yield SimpleNamespace(
            content=[SimpleNamespace(text='{"chart_type":"bar","x":"label","y":"value"}')]
        )

    monkeypatch.setitem(sys.modules, "claude_agent_sdk", SimpleNamespace(ClaudeAgentOptions=Options, query=query))
    plan = asyncio.run(
        conversation.plan_chart_with_llm(
            "Plot value by label",
            {
                "name": "table.csv",
                "rows": 1,
                "column_count": 2,
                "columns": [{"name": "label"}, {"name": "value"}],
                "head": [{"label": "a", "value": 1}],
            },
            [],
            model_name="claude-sonnet-5",
        )
    )

    assert captured["tools"] == []
    assert captured["skills"] == []
    assert plan["chart_type"] == "bar"


def test_parse_plan_accepts_fenced_cli_json():
    plan = runner._parse_plan({"result": '```json\n{"chart_type":"line","x":"date","y":"value"}\n```'})

    assert plan == {"chart_type": "line", "x": "date", "y": "value"}
