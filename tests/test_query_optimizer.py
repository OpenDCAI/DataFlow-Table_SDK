from __future__ import annotations

from processing_sdk_cc.internal.runtime.query_optimizer import build_join_optimizer_plan


def _profile(name: str, rows: int, columns: list[str], unique_counts: dict[str, int]) -> dict:
    return {
        "path": f"C:/data/{name}.csv",
        "shape": [rows, len(columns)],
        "columns": columns,
        "unique_counts": unique_counts,
    }


def test_query_optimizer_flags_low_cardinality_many_to_many_candidate() -> None:
    plan = build_join_optimizer_plan(
        task_objective="Merge input1 with input2 on storm_name and retain the payload.",
        data_profiling={
            "inputs": [
                _profile("input1", 1000, ["storm_name", "value"], {"storm_name": 10, "value": 1000}),
                _profile("input2", 800, ["storm_name", "payload"], {"storm_name": 8, "payload": 800}),
            ]
        },
    )

    assert plan["available"] is True
    assert plan["high_risk_candidate_count"] >= 1
    candidate = next(item for item in plan["candidates"] if item["left_key"] == "storm_name")
    assert candidate["risk"] == "high"
    assert "duplicate-key" in " ".join(plan["before_code_actions"])


def test_query_optimizer_keeps_unique_key_path_low_risk() -> None:
    plan = build_join_optimizer_plan(
        task_objective="Join input1 and input2 on the record_id field.",
        data_profiling={
            "inputs": [
                _profile("input1", 100, ["record_id", "value"], {"record_id": 100, "value": 100}),
                _profile("input2", 100, ["record_id", "payload"], {"record_id": 100, "payload": 100}),
            ]
        },
    )

    candidates = [item for item in plan["candidates"] if item["left_key"] == "record_id"]
    assert candidates
    assert candidates[0]["risk"] == "low"


def test_query_optimizer_does_not_run_without_join_operation() -> None:
    plan = build_join_optimizer_plan(
        task_objective="Normalize the amount column and write gt.csv.",
        data_profiling={"inputs": [_profile("input1", 10, ["amount"], {"amount": 10})]},
    )

    assert plan["available"] is False
