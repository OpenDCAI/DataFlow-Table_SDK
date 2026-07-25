import asyncio
import json

import pandas as pd

from tableflow.extraction.agents.hybrid_sql_agent import HybridSQLAgent
from tableflow.extraction.agents.repair_agent import ClaudeRepairAgent
from tableflow.extraction.config import ExtractionConfig
from tableflow.extraction.tools.repair_tools import (
    RepairToolContext,
    ast_diagnostics,
    canonical_sql,
    classify_failure,
    normalize_qualified_identifiers,
    sql_fingerprint,
)


def _csv_spec(path, table_name):
    return {
        "name": table_name,
        "type": "csv",
        "connection_config": {
            "file_path": str(path),
            "table_name": table_name,
        },
    }


def _payload(response):
    return json.loads(response["content"][0]["text"])


def _context(
    tmp_path,
    *,
    sql="SELECT missing FROM scores",
    error="Binder Error: column missing not found",
    reasons=("fast_execution_failed",),
    required=("name",),
    config=None,
):
    path = tmp_path / "scores.csv"
    pd.DataFrame(
        {
            "id": [1, 2, 3],
            "name": ["alice", "bob", "carol"],
            "value": [3, 7, 4],
            "status": ["open", "closed", "open"],
        }
    ).to_csv(path, index=False)
    return RepairToolContext(
        question="List the names of open scores.",
        datasource_specs=[_csv_spec(path, "scores")],
        required_columns=list(required),
        fast_result={
            "success": False,
            "last_sql": sql,
            "error": error,
            "query_result_data": None,
            "generation_plan": {},
            "sql_history": [{"sql": sql, "success": False}],
        },
        escalation_reasons=list(reasons),
        config=config or ExtractionConfig(repair_mode="evidence_v2"),
    )


def test_ast_diagnostics_and_mechanical_qualified_identifier_fix():
    profiles = [
        {
            "name": "scores",
            "columns": [{"name": "name"}, {"name": "status"}],
        }
    ]
    original = 'SELECT "scores.name" AS name FROM scores'

    normalized, changes = normalize_qualified_identifiers(
        original,
        profiles,
    )
    before = ast_diagnostics(original, profiles, ["name"])
    after = ast_diagnostics(normalized, profiles, ["name"])

    assert normalized == 'SELECT "scores"."name" AS name FROM scores'
    assert changes
    assert before["unknown_columns"] == [
        "scores.name (quoted qualified identifier)"
    ]
    assert after["blocking_issues"] == []


def test_ast_diagnostics_detects_unjoined_and_ambiguous_columns():
    profiles = [
        {
            "name": "scores",
            "columns": [{"name": "id"}, {"name": "name"}],
        },
        {
            "name": "owners",
            "columns": [{"name": "id"}, {"name": "name"}],
        },
    ]

    unjoined = ast_diagnostics(
        "SELECT owners.name FROM scores",
        profiles,
        ["name"],
    )
    ambiguous = ast_diagnostics(
        "SELECT name FROM scores JOIN owners ON scores.id = owners.id",
        profiles,
        ["name"],
    )

    assert unjoined["unbound_table_qualifiers"] == ["owners"]
    assert "unbound_table_qualifiers" in unjoined["blocking_issues"]
    assert ambiguous["ambiguous_unqualified_columns"] == ["name"]
    assert "ambiguous_unqualified_columns" in ambiguous["blocking_issues"]


def test_sql_fingerprint_is_ast_equivalent():
    first = "SELECT name FROM scores WHERE id = 1"
    second = ' select "name" from "scores" where "id"=1; '

    assert canonical_sql(first) == canonical_sql(second)
    assert sql_fingerprint(first) == sql_fingerprint(second)


def test_mechanical_repair_executes_without_claude(tmp_path):
    context = _context(
        tmp_path,
        sql='SELECT "scores.name" AS name FROM scores',
        error="Binder Error: referenced column scores.name not found",
    )

    result = context.try_mechanical_repair()

    assert result["success"] is True
    assert result["repair_selected_source"] == "deterministic_repair"
    assert result["mechanical_repair_applied"] is True
    assert result["query_result_data"]["row_count"] == 3


def test_failed_mechanical_attempt_updates_packet_with_new_error(tmp_path):
    facilities = tmp_path / "facilities.csv"
    apartments = tmp_path / "apartments.csv"
    pd.DataFrame(
        {"apt_id": [1, 2], "facility_code": ["A", "B"]}
    ).to_csv(facilities, index=False)
    pd.DataFrame(
        {"apt_id": [1, 2], "bedroom_count": [5, 2]}
    ).to_csv(apartments, index=False)
    sql = (
        'SELECT "Apartments.facility_code" AS facility_code '
        'FROM "Apartment_Facilities" JOIN "Apartments" '
        'ON "Apartment_Facilities.apt_id" = "Apartments.apt_id" '
        'WHERE "Apartments.bedroom_count" > 4'
    )
    context = RepairToolContext(
        question="List facilities for apartments with more than 4 bedrooms.",
        datasource_specs=[
            _csv_spec(facilities, "Apartment_Facilities"),
            _csv_spec(apartments, "Apartments"),
        ],
        required_columns=["facility_code"],
        fast_result={
            "success": False,
            "last_sql": sql,
            "error": "Referenced column Apartment_Facilities.apt_id",
            "sql_history": [{"sql": sql, "success": False}],
        },
        escalation_reasons=["fast_execution_failed"],
        config=ExtractionConfig(repair_mode="evidence_v2"),
    )

    result = context.try_mechanical_repair()

    assert result is None
    assert context.mechanical_repair_applied is True
    assert "Apartments.facility_code" in context.packet.execution_error
    assert context.packet.failure_class == "column_provider_mismatch"
    assert context.allowed_tools == [
        "repair_bindings",
        "submit_candidate",
        "submit_repair",
    ]
    assert context.packet.ast_diagnostics[
        "unknown_column_candidates"
    ]["Apartments.facility_code"] == ["apartment_facilities"]
    assert sql_fingerprint(context.packet.normalized_sql) in (
        context.packet.attempted_sql_fingerprints
    )
    diagnosis = _payload(context.repair_bindings())
    assert diagnosis["recommended_candidate_id"], diagnosis
    repaired = _payload(
        context.submit_candidate(
            diagnosis["recommended_candidate_id"],
            "The output column was bound to the wrong joined table.",
            "Bind facility_code to Apartment_Facilities.",
        )
    )
    assert repaired["success"] is True, repaired
    assert repaired["candidate_id"] == diagnosis["recommended_candidate_id"]
    assert repaired["row_count"] == 1


def test_repair_packet_is_compact_and_contains_no_benchmark_secrets(tmp_path):
    specs = []
    for index in range(8):
        path = tmp_path / f"table_{index}.csv"
        pd.DataFrame(
            {
                f"column_{column}": [f"value_{index}_{column}"]
                for column in range(15)
            }
        ).to_csv(path, index=False)
        specs.append(_csv_spec(path, f"table_{index}"))
    context = RepairToolContext(
        question="Return the matching value.",
        datasource_specs=specs,
        required_columns=["value"],
        fast_result={
            "success": False,
            "last_sql": "SELECT missing FROM table_0",
            "error": "column missing not found",
            "sql_history": [],
        },
        escalation_reasons=["fast_execution_failed"],
        config=ExtractionConfig(repair_mode="evidence_v2"),
    )

    payload = context.packet.payload()
    serialized = json.dumps(payload).lower()

    assert len(payload["candidate_schema"]) <= 6
    assert all(
        len(table["columns"]) <= 12
        for table in payload["candidate_schema"]
    )
    assert "benchmark_level" not in serialized
    assert "gold" not in serialized
    assert "column_mapping" not in serialized


def test_submission_rejects_direct_history_and_enforces_budget(tmp_path):
    config = ExtractionConfig(
        repair_mode="evidence_v2",
        repair_max_evidence_calls=0,
        repair_max_submissions=1,
    )
    context = _context(tmp_path, config=config)

    unchanged = _payload(
        context.submit_repair(
            "SELECT missing FROM scores",
            "The binding failed.",
            ["Use a valid column."],
        )
    )
    recovered = _payload(
        context.submit_repair(
            "SELECT name AS name FROM scores",
            "The Direct SQL selected a nonexistent column.",
            ["Bind the output to scores.name."],
        )
    )
    exhausted = _payload(
        context.submit_repair(
            "SELECT upper(name) AS name FROM scores",
            "Try another expression.",
            ["Change the projection expression."],
        )
    )

    assert unchanged["error_type"] == "unchanged_repair_sql"
    assert context.submission_count == 1
    assert recovered["success"] is True
    assert exhausted["error_type"] == "repair_budget_exhausted"


def test_binding_tool_builds_and_executes_candidate_without_sql_rewrite(
    tmp_path,
):
    facilities = tmp_path / "facilities.csv"
    apartments = tmp_path / "apartments.csv"
    pd.DataFrame(
        {"apt_id": [1, 2], "facility_code": ["Gym", "Pool"]}
    ).to_csv(facilities, index=False)
    pd.DataFrame(
        {"apt_id": [1, 2], "bedroom_count": [5, 2]}
    ).to_csv(apartments, index=False)
    sql = (
        "SELECT Apartments.facility_code AS facility_code "
        "FROM Apartment_Facilities JOIN Apartments "
        "ON Apartment_Facilities.apt_id = Apartments.apt_id "
        "WHERE Apartments.bedroom_count > 4"
    )
    context = RepairToolContext(
        question="List facility codes for apartments with over 4 bedrooms.",
        datasource_specs=[
            _csv_spec(facilities, "Apartment_Facilities"),
            _csv_spec(apartments, "Apartments"),
        ],
        required_columns=["facility_code"],
        fast_result={
            "success": False,
            "last_sql": sql,
            "error": "column Apartments.facility_code not found",
            "sql_history": [{"sql": sql, "success": False}],
        },
        escalation_reasons=["fast_execution_failed"],
        config=ExtractionConfig(repair_mode="evidence_v2"),
    )

    diagnosis = _payload(context.repair_bindings())
    candidate_id = diagnosis["recommended_candidate_id"]
    repaired = _payload(
        context.submit_candidate(
            candidate_id,
            "The output column is bound to the apartment table.",
            "Use the proven facility column provider.",
        )
    )

    assert candidate_id
    assert repaired["success"] is True
    assert repaired["candidate_id"] == candidate_id
    assert repaired["columns"] == ["facility_code"]
    assert repaired["row_count"] == 1
    assert context.selected_source == "claude_candidate_repair"


def test_static_invalid_proposal_does_not_consume_execution_budget(
    tmp_path,
):
    context = _context(
        tmp_path,
        config=ExtractionConfig(
            repair_mode="evidence_v2",
            repair_max_evidence_calls=0,
            repair_max_submissions=1,
        ),
    )

    invalid = _payload(
        context.submit_repair(
            "SELECT another_missing AS name FROM scores",
            "Try a different binding.",
            "Use another column.",
        )
    )
    valid = _payload(
        context.submit_repair(
            "SELECT name AS name FROM scores",
            "The selected column does not exist.",
            "Use scores.name.",
        )
    )

    assert invalid["error_type"] == "repair_static_validation_failed"
    assert context.static_rejection_count == 1
    assert valid["success"] is True
    assert context.submission_count == 1
    assert context.proposal_count == 2


def test_repeated_identical_evidence_returns_cached_payload(tmp_path):
    context = _context(
        tmp_path,
        error="Binder Error: candidate bindings are ambiguous",
        config=ExtractionConfig(
            repair_mode="evidence_v2",
            repair_max_evidence_calls=1,
        ),
    )

    first = _payload(context.find_semantic_evidence(["alice"], []))
    second = _payload(context.find_semantic_evidence(["alice"], []))

    assert first["success"] is True
    assert second["success"] is True
    assert second["cached"] is True
    assert context.evidence_calls == 1
    assert len(context.evidence_history) == 1


def test_empty_join_diagnosis_builds_value_backed_candidate(tmp_path):
    orders = tmp_path / "orders.csv"
    customers = tmp_path / "customers.csv"
    pd.DataFrame(
        {"customer_id": [1, 1, 2], "amount": [10, 20, 30]}
    ).to_csv(orders, index=False)
    pd.DataFrame(
        {"id": [1, 2, 3], "name": ["a", "b", "c"]}
    ).to_csv(customers, index=False)
    sql = (
        "SELECT orders.amount AS amount FROM orders "
        "JOIN customers ON orders.amount = customers.id"
    )
    context = RepairToolContext(
        question="List customer order amounts.",
        datasource_specs=[
            _csv_spec(orders, "orders"),
            _csv_spec(customers, "customers"),
        ],
        required_columns=["amount"],
        fast_result={
            "success": True,
            "last_sql": sql,
            "error": "",
            "query_result_data": {
                "columns": ["amount"],
                "row_count": 0,
                "data": [],
            },
            "sql_history": [{"sql": sql, "success": True}],
        },
        escalation_reasons=["empty_result"],
        config=ExtractionConfig(repair_mode="evidence_v2"),
    )

    diagnosis = _payload(context.explain_empty_result(sql))
    repaired = _payload(
        context.submit_candidate(
            diagnosis["recommended_candidate_id"],
            "The original join has no value overlap.",
            "Use the measured customer key join.",
        )
    )

    assert diagnosis["first_zero_stage"] == "join_1"
    assert diagnosis["generated_candidate_count"] >= 1
    assert repaired["success"] is True
    assert repaired["row_count"] == 3


def test_semantic_plan_builds_count_superlative_candidate(tmp_path):
    parts = tmp_path / "parts.csv"
    faults = tmp_path / "faults.csv"
    pd.DataFrame(
        {"part_id": [1, 2], "part_name": ["A", "B"]}
    ).to_csv(parts, index=False)
    pd.DataFrame(
        {"part_id": [1, 1, 2], "fault_id": [10, 11, 12]}
    ).to_csv(faults, index=False)
    sql = (
        "SELECT parts.part_name AS part_name FROM parts "
        "JOIN faults ON parts.part_id = faults.part_id "
        "ORDER BY faults.fault_id ASC LIMIT 1"
    )
    context = RepairToolContext(
        question="Which kind of part has the least number of faults?",
        datasource_specs=[
            _csv_spec(parts, "parts"),
            _csv_spec(faults, "faults"),
        ],
        required_columns=["part_name"],
        fast_result={
            "success": False,
            "last_sql": sql,
            "error": "ambiguous query semantics",
            "sql_history": [{"sql": sql, "success": False}],
        },
        escalation_reasons=["fast_execution_failed"],
        config=ExtractionConfig(repair_mode="evidence_v2"),
    )

    plan = _payload(context.build_semantic_repair_plan())
    repaired = _payload(
        context.submit_candidate(
            plan["recommended_candidate_id"],
            "The Direct SQL orders fault identifiers instead of counts.",
            "Group by part and order by the fault count.",
        )
    )

    assert plan["intent_contract"]["aggregate"] == "count"
    assert repaired["success"] is True
    assert repaired["preview"][0]["part_name"] == "B"


def test_semantic_repair_requires_evidence_before_submission(tmp_path):
    context = _context(
        tmp_path,
        sql=(
            "SELECT name AS name FROM scores "
            "WHERE status = 'not-a-real-status'"
        ),
        error="empty result",
        reasons=("empty_result",),
    )

    rejected = _payload(
        context.submit_repair(
            "SELECT name AS name FROM scores WHERE status = 'open'",
            "The predicate value does not occur.",
            ["Use an observed status value."],
        )
    )
    context.explain_empty_result(context.packet.previous_sql)
    accepted = _payload(
        context.submit_repair(
            "SELECT name AS name FROM scores WHERE status = 'open'",
            "The predicate value does not occur.",
            ["Use the observed status value open."],
        )
    )

    assert rejected["error_type"] == "repair_evidence_required"
    assert context.submission_count == 1
    assert accepted["success"] is True


def test_zero_evidence_budget_allows_direct_submission(tmp_path):
    context = _context(
        tmp_path,
        sql=(
            "SELECT name AS name FROM scores "
            "WHERE status = 'not-a-real-status'"
        ),
        error="empty result",
        reasons=("empty_result",),
        config=ExtractionConfig(
            repair_mode="evidence_v2",
            repair_max_evidence_calls=0,
        ),
    )

    accepted = _payload(
        context.submit_repair(
            "SELECT name AS name FROM scores WHERE status = 'open'",
            "The predicate value does not occur.",
            ["Use the observed status value open."],
        )
    )

    assert context.allowed_tools == ["submit_repair"]
    assert accepted["success"] is True


def test_evidence_budget_and_semantic_value_search(tmp_path):
    context = _context(
        tmp_path,
        error="Binder Error: candidate bindings are ambiguous",
        config=ExtractionConfig(
            repair_mode="evidence_v2",
            repair_max_evidence_calls=1,
        ),
    )

    first = _payload(
        context.find_semantic_evidence(["alice"], ["not_scores"])
    )
    second = _payload(context.find_semantic_evidence(["open"], []))

    assert first["success"] is True
    assert first["evidence"][0]["column"] == "name"
    assert first["searched_all_datasources"] is True
    assert second["error_type"] == "repair_evidence_budget_exhausted"


def test_semantic_evidence_adds_question_columns_and_join_path(tmp_path):
    facilities = tmp_path / "facilities.csv"
    apartments = tmp_path / "apartments.csv"
    pd.DataFrame(
        {"apt_id": [1, 2], "facility_code": ["Gym", "Pool"]}
    ).to_csv(facilities, index=False)
    pd.DataFrame(
        {"apt_id": [1, 2], "bedroom_count": [5, 2]}
    ).to_csv(apartments, index=False)
    context = RepairToolContext(
        question=(
            "List facility codes for apartments with more than "
            "four bedrooms."
        ),
        datasource_specs=[
            _csv_spec(facilities, "facilities"),
            _csv_spec(apartments, "apartments"),
        ],
        required_columns=["facility_code"],
        fast_result={
            "success": False,
            "last_sql": (
                "SELECT apartments.facility_code FROM apartments"
            ),
            "error": "column facility_code not found",
            "sql_history": [],
        },
        escalation_reasons=["fast_execution_failed"],
        config=ExtractionConfig(repair_mode="evidence_v2"),
    )

    evidence = _payload(
        context.find_semantic_evidence(
            ["facility_code"],
            ["apartments"],
        )
    )

    evidence_columns = {
        (row["table"], row["column"])
        for row in evidence["evidence"]
    }
    joins = {
        (row["left"], row["right"])
        for row in evidence["supported_joins"]
    }
    coherent_paths = evidence["coherent_paths"]
    assert ("facilities", "facility_code") in evidence_columns
    assert ("apartments", "bedroom_count") in evidence_columns
    assert (
        ("facilities.apt_id", "apartments.apt_id") in joins
        or ("apartments.apt_id", "facilities.apt_id") in joins
    )
    assert coherent_paths[0]["output_binding"] == (
        "facilities.facility_code"
    )
    assert coherent_paths[0]["predicate_binding"] == (
        "apartments.bedroom_count"
    )


def test_join_evidence_reports_overlap_and_fanout(tmp_path):
    left = tmp_path / "orders.csv"
    right = tmp_path / "customers.csv"
    pd.DataFrame(
        {"customer_id": [1, 1, 2], "amount": [10, 20, 30]}
    ).to_csv(left, index=False)
    pd.DataFrame(
        {"id": [1, 2, 3], "name": ["a", "b", "c"]}
    ).to_csv(right, index=False)
    context = RepairToolContext(
        question="List customer order amounts.",
        datasource_specs=[
            _csv_spec(left, "orders"),
            _csv_spec(right, "customers"),
        ],
        required_columns=["amount"],
        fast_result={
            "success": False,
            "last_sql": (
                "SELECT amount FROM orders "
                "JOIN customers ON orders.amount = customers.id"
            ),
            "error": "weak join path",
            "sql_history": [],
        },
        escalation_reasons=["fast_execution_failed"],
        config=ExtractionConfig(repair_mode="evidence_v2"),
    )

    evidence = _payload(
        context.verify_join_path(
            "orders",
            "customer_id",
            "customers",
            "id",
        )
    )

    assert evidence["success"] is True
    assert evidence["overlap_count"] == 2
    assert evidence["join_rows"] == 3
    assert evidence["support"] == "high"


def test_unsupported_join_returns_value_backed_alternatives(tmp_path):
    left = tmp_path / "orders.csv"
    right = tmp_path / "customers.csv"
    pd.DataFrame(
        {"customer_id": [1, 1, 2], "amount": [10, 20, 30]}
    ).to_csv(left, index=False)
    pd.DataFrame(
        {"id": [1, 2, 3], "name": ["a", "b", "c"]}
    ).to_csv(right, index=False)
    context = RepairToolContext(
        question="List customer order amounts.",
        datasource_specs=[
            _csv_spec(left, "orders"),
            _csv_spec(right, "customers"),
        ],
        required_columns=["amount"],
        fast_result={
            "success": False,
            "last_sql": (
                "SELECT amount FROM orders JOIN customers "
                "ON orders.amount = customers.id"
            ),
            "error": "weak join path",
            "sql_history": [],
        },
        escalation_reasons=["fast_execution_failed"],
        config=ExtractionConfig(repair_mode="evidence_v2"),
    )

    evidence = _payload(
        context.verify_join_path(
            "orders",
            "amount",
            "customers",
            "id",
        )
    )

    alternatives = {
        (row["left"], row["right"])
        for row in evidence["supported_alternatives"]
    }
    assert evidence["support"] == "none"
    assert (
        ("orders.customer_id", "customers.id") in alternatives
        or ("customers.id", "orders.customer_id") in alternatives
    )


def test_join_evidence_normalizes_mixed_key_types(tmp_path):
    left = tmp_path / "left.csv"
    right = tmp_path / "right.csv"
    pd.DataFrame({"key": ["1", "2", "missing"]}).to_csv(
        left,
        index=False,
    )
    pd.DataFrame({"key": [1, 2, 3]}).to_csv(right, index=False)
    context = RepairToolContext(
        question="Join the records.",
        datasource_specs=[
            _csv_spec(left, "left_table"),
            _csv_spec(right, "right_table"),
        ],
        required_columns=["key"],
        fast_result={
            "success": False,
            "last_sql": (
                "SELECT left_table.key AS key FROM left_table "
                "JOIN right_table ON left_table.key = right_table.key"
            ),
            "error": "weak join path",
            "sql_history": [],
        },
        escalation_reasons=["fast_execution_failed"],
        config=ExtractionConfig(repair_mode="evidence_v2"),
    )
    context._frames = {
        "left_table": pd.DataFrame({"key": ["1", "2", "missing"]}),
        "right_table": pd.DataFrame({"key": [1, 2, 3]}),
    }

    evidence = _payload(
        context.verify_join_path(
            "left_table",
            "key",
            "right_table",
            "key",
        )
    )

    assert evidence["success"] is True
    assert evidence["overlap_count"] == 2
    assert evidence["join_rows"] == 2


def test_join_evidence_detects_independent_numeric_key_offsets(tmp_path):
    left = tmp_path / "left.csv"
    right = tmp_path / "right.csv"
    pd.DataFrame({"apt_id": [1001, 1002, 1005]}).to_csv(
        left,
        index=False,
    )
    pd.DataFrame({"apt_id": [5001, 5002, 5005, 5007]}).to_csv(
        right,
        index=False,
    )
    context = RepairToolContext(
        question="Join apartment records.",
        datasource_specs=[
            _csv_spec(left, "left_table"),
            _csv_spec(right, "right_table"),
        ],
        required_columns=["apt_id"],
        fast_result={
            "success": False,
            "last_sql": (
                "SELECT left_table.apt_id FROM left_table "
                "WHERE 1 = 0"
            ),
            "error": "empty result",
            "sql_history": [],
        },
        escalation_reasons=["empty_result"],
        config=ExtractionConfig(repair_mode="evidence_v2"),
    )

    evidence = _payload(
        context.verify_join_path(
            "left_table",
            "apt_id",
            "right_table",
            "apt_id",
        )
    )

    assert evidence["support"] == "high"
    assert evidence["support_type"] == (
        "offset_normalized_key_overlap"
    )
    assert evidence["normalized_overlap_count"] == 3
    assert evidence["left_offset"] == 1000
    assert evidence["right_offset"] == 5000
    assert "left_table.apt_id - 1000" in (
        evidence["normalization_expression"]
    )
    raw_submission = _payload(
        context.submit_repair(
            (
                "SELECT left_table.apt_id AS apt_id FROM left_table "
                "JOIN right_table ON "
                "left_table.apt_id = right_table.apt_id"
            ),
            "The raw keys do not overlap.",
            "Join the corresponding apartment keys.",
        )
    )
    normalized_submission = _payload(
        context.submit_repair(
            (
                "SELECT left_table.apt_id AS apt_id FROM left_table "
                "JOIN right_table ON "
                "(left_table.apt_id - 1000) = "
                "(right_table.apt_id - 5000)"
            ),
            "The raw keys have independent offsets.",
            "Remove each datasource's measured key offset.",
        )
    )
    assert raw_submission["error_type"] == (
        "repair_unsupported_raw_join"
    )
    assert normalized_submission["success"] is True
    assert normalized_submission["row_count"] == 3


def test_empty_result_diagnosis_locates_first_zero_predicate(tmp_path):
    context = _context(
        tmp_path,
        sql=(
            "SELECT name AS name FROM scores "
            "WHERE status = 'not-a-real-status'"
        ),
        error="empty result",
        reasons=("empty_result",),
    )

    diagnosis = _payload(
        context.explain_empty_result(context.packet.previous_sql)
    )

    assert diagnosis["success"] is True
    assert diagnosis["stages"][0]["stage"] == "base_from"
    assert diagnosis["stages"][0]["row_count"] == 3
    assert diagnosis["first_zero_stage"] == "predicate_1"


def test_hybrid_uses_evidence_v2_only_when_requested():
    evidence = HybridSQLAgent(
        ExtractionConfig(repair_mode="evidence_v2"),
        fast_agent=object(),
    )
    legacy = HybridSQLAgent(
        ExtractionConfig(repair_mode="legacy"),
        fast_agent=object(),
    )

    assert isinstance(evidence.repair_agent, ClaudeRepairAgent)
    assert not isinstance(legacy.repair_agent, ClaudeRepairAgent)


def test_repair_agent_builds_strict_mcp_only_options(tmp_path, monkeypatch):
    context = _context(tmp_path)
    captured = {}

    class Options:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    async def query(*, prompt, options):
        captured["prompt"] = prompt
        captured["options"] = options
        if False:
            yield None

    monkeypatch.setattr(
        "tableflow.extraction.agents.repair_agent._load_sdk_symbols",
        lambda: {
            "query": query,
            "ClaudeAgentOptions": Options,
        },
    )
    monkeypatch.setattr(
        "tableflow.extraction.agents.repair_agent.RepairToolContext",
        lambda **kwargs: context,
    )

    result = asyncio.run(
        ClaudeRepairAgent(
            ExtractionConfig(
                repair_mode="evidence_v2",
                settings_path=None,
            )
        ).run(
            question=context.question,
            datasource_specs=context.datasource_specs,
            required_columns=context.required_columns,
            fast_result=context.fast_result,
            escalation_reasons=context.escalation_reasons,
        )
    )

    assert captured["tools"] == []
    assert captured["strict_mcp_config"] is True
    assert captured["max_turns"] == 4
    assert all(
        name.startswith("mcp__repair_sql__")
        for name in captured["allowed_tools"]
    )
    assert "gold" not in captured["prompt"].lower()
    assert result["success"] is False


def test_repair_agent_auto_submits_validated_candidate_without_sdk(
    tmp_path,
    monkeypatch,
):
    context = _context(
        tmp_path,
        sql=(
            "SELECT value AS score, name AS person "
            "FROM scores WHERE status = 'open'"
        ),
        error="Final SELECT is missing required aliases: ['name']",
        required=("name",),
    )
    monkeypatch.setattr(
        "tableflow.extraction.agents.repair_agent.RepairToolContext",
        lambda **kwargs: context,
    )

    def unexpected_sdk_load():
        raise AssertionError("SDK should not run for a validated candidate")

    monkeypatch.setattr(
        "tableflow.extraction.agents.repair_agent._load_sdk_symbols",
        unexpected_sdk_load,
    )

    result = asyncio.run(
        ClaudeRepairAgent(
            ExtractionConfig(
                repair_mode="evidence_v2",
                repair_auto_submit_candidates=True,
            )
        ).run(
            question=context.question,
            datasource_specs=context.datasource_specs,
            required_columns=context.required_columns,
            fast_result=context.fast_result,
            escalation_reasons=context.escalation_reasons,
        )
    )

    assert result["success"] is True
    assert result["repair_selected_source"] == (
        "deterministic_candidate_repair"
    )
    assert result["llm_total_tokens"] == 0
    assert [
        row["tool"] for row in result["tool_call_history"]
    ] == ["repair_bindings", "submit_candidate"]


def test_high_semantic_risk_routes_to_distinct_repair_failure_class():
    failure_class = classify_failure(
        {
            "success": True,
            "last_sql": "SELECT SUM(amount) AS total FROM sales",
            "error": "",
        },
        [
            "high_semantic_risk",
            "semantic_risk:all_result_values_null",
        ],
        ["total"],
    )

    assert failure_class == "high_semantic_risk"
