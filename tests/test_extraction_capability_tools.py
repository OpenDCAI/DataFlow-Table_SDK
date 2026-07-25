import json

from tableflow.extraction.agents.sql_agent import ClaudeSQLAgent
from tableflow.extraction.config import ExtractionConfig
from tableflow.extraction.tools.core_tools import CoreToolContext
from tableflow.extraction.tools.core_tools import datasource_set_plan, rank_datasources


def _csv_context(tmp_path, *, policy="capability_aggregated"):
    path = tmp_path / "scores.csv"
    path.write_text("name,score\nalice,3\nbob,7\n", encoding="utf-8")
    context = CoreToolContext(
        question="List names with score greater than 5.",
        datasource_specs=[
            {
                "name": "scores",
                "type": "csv",
                "connection_config": {
                    "file_path": str(path),
                    "table_name": "scores",
                },
            }
        ],
        required_columns=["name"],
    )
    context.resolved_tool_policy = policy
    return context


def test_prepare_query_context_returns_only_requested_fair_evidence(tmp_path):
    context = _csv_context(tmp_path)

    payload = context.prepare_query_context(["intent", "predicate_semantics"])

    assert payload["requested_aspects"] == ["intent", "predicate_semantics"]
    assert set(payload["evidence"]) == {"intent", "predicate_semantics"}
    serialized = json.dumps(payload).lower()
    assert "gold_sql" not in serialized
    assert "column_mapping_by_split" not in serialized
    assert "registry" not in serialized


def test_datasources_aspect_bundles_ranking_set_and_join_evidence(tmp_path):
    context = _csv_context(tmp_path)

    payload = context.prepare_query_context(["datasources"])
    evidence = payload["evidence"]["datasources"]

    assert payload["requested_aspects"] == ["datasources"]
    assert set(evidence) >= {
        "ranked_datasources",
        "datasource_set_evidence",
        "join_hints",
    }


def test_capability_policy_exposes_context_and_execution_only():
    agent = ClaudeSQLAgent(
        ExtractionConfig(tool_policy="capability_aggregated", enable_image_tools=False)
    )

    assert agent._allowed_tools(policy="capability_aggregated") == [
        "mcp__table_sql__prepare_query_context",
        "mcp__table_sql__execute_sql",
    ]


def test_capability_policy_removes_unrelated_sdk_builtin_tool_schemas(tmp_path):
    context = _csv_context(tmp_path)
    agent = ClaudeSQLAgent(
        ExtractionConfig(tool_policy="capability_aggregated", enable_image_tools=False)
    )

    options = agent._options(context)

    assert options["tools"] == [
        "mcp__table_sql__prepare_query_context",
        "mcp__table_sql__execute_sql",
    ]


def test_required_alias_check_is_scoped_to_capability_policy(tmp_path):
    capability_context = _csv_context(tmp_path, policy="capability_aggregated")
    baseline_context = _csv_context(tmp_path, policy="baseline")

    capability_result = capability_context.execute_sql("SELECT score FROM scores")
    baseline_result = baseline_context.execute_sql("SELECT score FROM scores")

    assert capability_result.get("isError", False) is False
    assert capability_context.sql_history[-1]["error_type"] == "missing_required_columns"
    assert baseline_result.get("isError", False) is False


def test_capability_policy_normalizes_semantically_equivalent_output_alias(tmp_path):
    context = _csv_context(tmp_path)

    result = context.execute_sql("SELECT name AS person_name FROM scores")
    payload = json.loads(result["content"][0]["text"])

    assert payload["success"] is True
    assert payload["columns"] == ["name"]
    assert payload["preview"][0] == {"name": "alice"}


def test_capability_policy_marks_empty_result_for_one_evidence_based_repair(tmp_path):
    context = _csv_context(tmp_path)

    result = context.execute_sql("SELECT name FROM scores WHERE score > 100")
    payload = json.loads(result["content"][0]["text"])

    assert payload["success"] is False
    assert payload["error_type"] == "empty_result"
    assert payload["repair_required"] is True
    assert context.last_success["row_count"] == 0


def test_datasource_set_prefers_dirty_tables_with_normalized_join_evidence(tmp_path):
    tables = {
        "natural_entities": (
            "Aircraft_ID,Aircraft\n15451,Model A1\n15452,Model B2\n"
        ),
        "natural_events": (
            "Location,Winning_Aircraft\nPort X,19470\nPort Y,19471\n"
        ),
        "dirty_entities": (
            "k0,field_559\nEMP000001,Model A1\nEMP000002,Model B2\n"
        ),
        "dirty_events": (
            'k1,col_741\n000001,"Harbor A, City A"\n000002,"Harbor B, City B"\n'
        ),
    }
    specs = []
    for name, content in tables.items():
        path = tmp_path / f"{name}.csv"
        path.write_text(content, encoding="utf-8")
        specs.append(
            {
                "name": name,
                "type": "csv",
                "connection_config": {"file_path": str(path), "table_name": name},
            }
        )

    ranked = rank_datasources(
        specs,
        question="List the location and aircraft name.",
        required_columns=["Location", "Aircraft"],
        sample_values=2,
    )
    plan = datasource_set_plan(
        specs,
        question="List the location and aircraft name.",
        required_columns=["Location", "Aircraft"],
        sample_values=2,
        top_k=3,
    )

    normalized_joins = [
        candidate
        for item in ranked
        for candidate in item.get("join_candidates", [])
        if any("normalized_key_overlap=" in evidence for evidence in candidate.get("evidence", []))
    ]
    selected_names = {str(item.get("name")) for item in plan["selected_datasource_set"]}

    assert normalized_joins
    assert normalized_joins[0]["requires_normalization"] is True
    assert "raw equality" in normalized_joins[0]["normalization_hint"].lower()
    assert selected_names == {"dirty_entities", "dirty_events"}
    assert plan["covered_requirements"] == ["Aircraft", "Location"]
    assert plan["join_path_risk"] == "low"


def test_aggregated_context_puts_coherent_plan_before_raw_evidence(tmp_path):
    context = _csv_context(tmp_path)

    payload = context.prepare_query_context(["intent", "semantics", "datasources"])

    assert next(iter(payload)) == "recommended_plan_evidence"
    assert payload["recommended_plan_evidence"]["selected_datasources"] == ["scores"]
    assert payload["recommended_plan_evidence"]["required_output_aliases"] == ["name"]


def test_datasource_set_keeps_a_bridge_table_that_connects_output_tables(tmp_path):
    contents = {
        "engineers": "engineer_id,first_name,last_name\n1,Ada,Lovelace\n2,Grace,Hopper\n",
        "engineer_skills": "engineer_id,skill_id\n1,10\n2,20\n",
        "skills": "skill_id,skill_description\n10,SQL\n20,Python\n",
    }
    specs = []
    for name, content in contents.items():
        path = tmp_path / f"{name}.csv"
        path.write_text(content, encoding="utf-8")
        specs.append(
            {
                "name": name,
                "type": "csv",
                "connection_config": {"file_path": str(path), "table_name": name},
            }
        )

    plan = datasource_set_plan(
        specs,
        question="List every engineer first name, last name, and skill description.",
        required_columns=["first_name", "last_name", "skill_description"],
        sample_values=2,
        top_k=3,
    )

    assert {item["name"] for item in plan["selected_datasource_set"]} == {
        "engineers",
        "engineer_skills",
        "skills",
    }
    assert plan["candidate_sets"][0]["bridge_sources"] == ["engineer_skills"]
