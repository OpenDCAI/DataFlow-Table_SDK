"""Zero-model execution counterexamples and a read-only recorded-action audit."""

import argparse
import ast
import copy
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re

import duckdb
import sqlglot
from sqlglot import exp

from tableflow.extraction.agents.interactive_sql_agent import InteractiveSQLAgent


CASES = [
    ("multiplicity", "SELECT x FROM t", "SELECT DISTINCT x FROM t"),
    ("row_limit", "SELECT x FROM t ORDER BY x LIMIT 1", "SELECT x FROM t ORDER BY x LIMIT 2"),
    ("top_selection", "SELECT x FROM t ORDER BY x ASC LIMIT 1", "SELECT x FROM t ORDER BY x DESC LIMIT 1"),
    ("offset", "SELECT x FROM t ORDER BY x LIMIT 1 OFFSET 0", "SELECT x FROM t ORDER BY x LIMIT 1 OFFSET 2"),
    ("set_multiplicity", "SELECT 1 UNION SELECT 1", "SELECT 1 UNION ALL SELECT 1"),
    ("cte_projection", "WITH q AS (SELECT x FROM t) SELECT * FROM q",
     "WITH q AS (SELECT 2*x AS x FROM t) SELECT * FROM q"),
    ("multiple_statements", "SELECT 1; SELECT 2", "SELECT 1; SELECT 3"),
    ("output_name", "SELECT 1 AS old_name", "SELECT 1 AS required_name"),
]


def frozen_gate(source):
    module = ast.parse(source.read_text(encoding="utf-8"))
    original = next(node for node in module.body
                    if isinstance(node, ast.ClassDef) and node.name == "InteractiveSQLAgent")
    methods = [copy.deepcopy(node) for node in original.body
               if isinstance(node, ast.FunctionDef)
               and node.name in {"_fingerprint", "_has_substantive_sql_change", "_select_expressions"}]
    if len(methods) != 3:
        raise ValueError("Expected the three frozen pure SQL helper methods")
    reduced = ast.Module(body=[ast.ClassDef(name="InteractiveSQLAgent", bases=[], keywords=[],
                                          body=methods, decorator_list=[])], type_ignores=[])
    namespace = {"sqlglot": sqlglot, "exp": exp, "hashlib": hashlib, "re": re, "json": json}
    exec(compile(ast.fix_missing_locations(reduced), str(source), "exec"), namespace)
    return namespace["InteractiveSQLAgent"]


def blocked(gate, previous, candidate):
    return (gate._fingerprint(previous) == gate._fingerprint(candidate)
            or not gate._has_substantive_sql_change(previous, candidate))


def audit(prepared, run_dir, output):
    hashes = json.loads((prepared / "freeze_hashes.json").read_text())
    for name, expected in hashes.items():
        if hashlib.sha256((prepared / name).read_bytes()).hexdigest() != expected:
            raise ValueError("Frozen input changed: " + name)
    source = prepared / "sources/current/tableflow/extraction/agents/interactive_sql_agent.py"
    old = frozen_gate(source)
    counterexamples = []
    with duckdb.connect(":memory:") as connection:
        connection.execute("CREATE TABLE t AS SELECT * FROM (VALUES (1), (1), (2)) AS v(x)")
        for name, before, after in CASES:
            cursor = connection.execute(before)
            first = {"columns": [c[0] for c in cursor.description], "rows": cursor.fetchall()}
            cursor = connection.execute(after)
            second = {"columns": [c[0] for c in cursor.description], "rows": cursor.fetchall()}
            assert first != second, name
            assert not blocked(InteractiveSQLAgent, before, after), name
            counterexamples.append({"case": name, "previous_sql": before, "candidate_sql": after,
                "previous_result": first, "candidate_result": second,
                "frozen_gate_blocks": blocked(old, before, after), "repaired_gate_blocks": False})

    journal = (run_dir / "records.jsonl").read_bytes()
    records, incomplete_tail = [], False
    lines = journal.splitlines()
    for index, line in enumerate(lines):
        if not line.strip():
            continue
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError:
            if index != len(lines) - 1 or journal.endswith(b"\n"):
                raise
            incomplete_tail = True
    pairs = []
    for item in records:
        prior = {}
        for action in item["record"].get("actions", []):
            if action.get("action") != "submit_sql":
                continue
            phase = action.get("phase")
            args = action.get("arguments") or {}
            sql = str(args.get("sql") or args.get("text") or "")
            if prior.get(phase):
                previous = prior[phase]
                old_block, new_block = blocked(old, previous, sql), blocked(InteractiveSQLAgent, previous, sql)
                pairs.append({"arm": item["arm"], "task_id": item["task_id"],
                    "attempt": item["attempt"], "phase": phase,
                    "previous_sql_sha256": hashlib.sha256(previous.encode()).hexdigest(),
                    "candidate_sql_sha256": hashlib.sha256(sql.encode()).hexdigest(),
                    "frozen_gate_blocks": old_block, "repaired_gate_blocks": new_block})
            if (action.get("response") or {}).get("passed") is False:
                prior[phase] = sql
    report = {"time_utc": datetime.now(timezone.utc).isoformat(), "model_requests": 0,
        "frozen_files_verified": len(hashes), "frozen_source": str(source),
        "frozen_source_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
        "journal_snapshot_sha256": hashlib.sha256(journal).hexdigest(),
        "incomplete_tail_ignored": incomplete_tail, "attempt_records": len(records),
        "execution_counterexamples": counterexamples, "recorded_submission_pairs": pairs,
        "observed_gate_differences": [p for p in pairs if p["frozen_gate_blocks"] != p["repaired_gate_blocks"]],
        "limitation": "Only submitted action pairs are observed; unsubmitted internal proposals are not audited. No accuracy gain inferred."}
    if output.resolve().is_relative_to(run_dir.resolve()):
        raise ValueError("Audit output must not modify the active run directory")
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, ensure_ascii=True, indent=2) + "\n", encoding="utf-8")
    return {"output": str(output), "model_requests": 0, "frozen_files_verified": len(hashes),
            "counterexamples": len(counterexamples), "old_gate_false_vetoes": sum(c["frozen_gate_blocks"] for c in counterexamples),
            "attempt_records": len(records), "recorded_submission_pairs": len(pairs),
            "observed_gate_differences": len(report["observed_gate_differences"])}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--prepared", type=Path, required=True)
    parser.add_argument("--run-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(audit(args.prepared, args.run_dir, args.output)))
