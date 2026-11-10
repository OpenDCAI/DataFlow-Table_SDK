"""Result-changing repairs must survive the duplicate-submission gate."""

import duckdb
import pytest

from tableflow.extraction.core.sql_repair_change import may_change_sql_result
from tableflow.extraction.agents.interactive_sql_agent import (
    InteractiveExtractionTurn,
    InteractiveSQLAgent,
    _Session,
)


@pytest.mark.parametrize("previous,candidate", [
    ("SELECT x FROM t", "SELECT DISTINCT x FROM t"),
    ("SELECT x FROM t ORDER BY x LIMIT 1", "SELECT x FROM t ORDER BY x LIMIT 2"),
    ("SELECT x FROM t ORDER BY x ASC LIMIT 1", "SELECT x FROM t ORDER BY x DESC LIMIT 1"),
    ("SELECT x FROM t ORDER BY x LIMIT 1 OFFSET 0", "SELECT x FROM t ORDER BY x LIMIT 1 OFFSET 2"),
    ("SELECT 1 UNION SELECT 1", "SELECT 1 UNION ALL SELECT 1"),
    ("WITH q AS (SELECT x FROM t) SELECT * FROM q", "WITH q AS (SELECT x * 2 AS x FROM t) SELECT * FROM q"),
    ("SELECT 1; SELECT 2", "SELECT 1; SELECT 3"),
    ("SELECT 'Case  Sensitive'", "SELECT 'case sensitive'"),
    ("SELECT x FROM t ORDER BY x", "SELECT x FROM t ORDER BY x DESC"),
    ("SELECT sum(x) OVER (ORDER BY x ROWS UNBOUNDED PRECEDING) FROM t",
     "SELECT sum(x) OVER (ORDER BY x ROWS CURRENT ROW) FROM t"),
])
def test_real_execution_counterexamples(previous, candidate):
    with duckdb.connect(":memory:") as connection:
        connection.execute("CREATE TABLE t AS SELECT * FROM (VALUES (1), (1), (2)) AS v(x)")
        before = connection.execute(previous).fetchall()
        after = connection.execute(candidate).fetchall()
    assert before != after
    assert may_change_sql_result(previous, candidate)


@pytest.mark.parametrize("previous,candidate", [
    ("SELECT x FROM t", " select X from T; "),
    ("SELECT x FROM t", "SELECT /* explanatory comment */ x FROM t"),
    ("SELECT 1; SELECT 2", "select 1; select 2;"),
    ("SELECT 'a b'", "SELECT 'a b'"),
])
def test_structural_duplicates(previous, candidate):
    assert not may_change_sql_result(previous, candidate)


def test_output_names_are_part_of_the_contract():
    before, after = "SELECT 1 AS old_name", "SELECT 1 AS required_name"
    with duckdb.connect(":memory:") as connection:
        old_name = connection.execute(before).description[0][0]
        new_name = connection.execute(after).description[0][0]
    assert old_name != new_name
    assert may_change_sql_result(before, after)


def test_nested_output_aliases_are_not_discarded():
    assert may_change_sql_result(
        "WITH q AS (SELECT 1 AS x) SELECT x FROM q",
        "WITH q AS (SELECT 1 AS y) SELECT x FROM q",
    )


@pytest.mark.parametrize("previous,candidate", [
    ("SELECT FROM", "SELECT 1"),
    ("SELECT FROM", "SELECT WHERE"),
    ("", "SELECT 1"),
    ("VACUUM t", "VACUUM t;"),
])
def test_uncertain_parsing_does_not_block_repair(previous, candidate):
    assert may_change_sql_result(previous, candidate)


@pytest.mark.parametrize("previous,candidate", [
    ("SELECT 1; SELECT 2", "SELECT 1; SELECT 3"),
    ("SELECT x FROM t", "SELECT DISTINCT x FROM t"),
    ("SELECT x FROM t ORDER BY x LIMIT 1", "SELECT x FROM t ORDER BY x DESC LIMIT 1"),
    ("SELECT 1 AS old_name", "SELECT 1 AS required_name"),
    ("SELECT FROM 'Case  Sensitive'", "SELECT FROM 'case sensitive'"),
])
def test_failed_fingerprint_does_not_bypass_complete_change_check(previous, candidate):
    agent = InteractiveSQLAgent.__new__(InteractiveSQLAgent)
    session = _Session(messages=[], failed_sql_fingerprints={agent._fingerprint(previous)})
    turn = InteractiveExtractionTurn(
        task_id="generic-task", mode="interactive", phase=1,
        objective="Return the requested result.", feedback="Rejected.",
        allowed_actions=("submit_sql",), action_descriptions={},
        history=({"action": "submit_sql", "arguments": {"sql": previous},
                  "response": {"passed": False}},),
    )
    assert not agent._is_non_substantive_rejected_submission(
        {"action": "submit_sql", "arguments": {"sql": candidate}}, turn, session
    )
    assert agent._is_non_substantive_rejected_submission(
        {"action": "submit_sql", "arguments": {"sql": previous}}, turn, session
    )
