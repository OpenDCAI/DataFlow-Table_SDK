import pandas as pd

from tableflow.visualization.advanced import _build_spec, _count_bar_spec, _histogram_spec, _temporal_columns
from tableflow.visualization.conversation import _normalize_plan
from tableflow_bench.visualization.materialize import materialize_task, task_question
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


def test_plan_normalization_repairs_chart_channel_roles():
    preview = {
        "columns": [
            {"name": "label", "dtype": "str"},
            {"name": "amount", "dtype": "float64"},
            {"name": "id", "dtype": "int64"},
        ]
    }
    histogram = _normalize_plan({"chart_type": "histogram", "x": "label", "y": "amount"}, preview)
    scatter = _normalize_plan({"chart_type": "scatter", "x": "label", "y": "amount"}, preview)
    assert histogram["x"] == "amount"
    assert histogram["y"] is None
    assert scatter["x"] in {"amount", "id"}
    assert scatter["y"] in {"amount", "id"}
    assert scatter["x"] != scatter["y"]


def test_numeric_columns_are_not_inferred_as_temporal():
    frame = pd.DataFrame({"id": [2020, 2021, 2022], "label": ["a", "b", "c"]})
    assert "id" not in _temporal_columns(frame)


def test_explicit_bar_plan_wins_over_temporal_inference():
    frame = pd.DataFrame(
        {"date": pd.to_datetime(["2024-01-01", "2024-02-01"]), "amount": [2, 3], "label": ["a", "b"]}
    )
    spec = _build_spec(
        frame,
        task="",
        plan={"chart_type": "bar"},
        chart_type="bar",
        x="label",
        y="amount",
        title="",
        limit=20,
        source_name="demo.csv",
    )
    assert spec["chart_type"] == "bar"
    assert spec["x"] == "label"
    assert spec["y"] == "amount"


def test_derived_count_is_not_reported_as_physical_field():
    frame = pd.DataFrame({"label": ["a", "b", "a"], "value": [1, 2, 3]})
    assert _histogram_spec(frame, "value", "", 20)["y"] is None
    assert _count_bar_spec(frame, "label", "", 20)["y"] is None


def test_semantic_score_accepts_derived_count():
    artifact = {"spec": {"chart_type": "bar", "x": "label", "y": None}}
    task = {"chart": "Bar", "vis_obj": {"x_name": "label", "y_name": "COUNT(*)"}}
    scores = _semantic_scores(artifact, task)
    assert scores == {"chart_type_match": 1, "x_match": 1, "y_match": 1, "semantic_score": 1.0}
