"""Read only completed fresh outcomes; preserve missing/infra rather than zero filling."""

import json
from pathlib import Path
import statistics

ROOT = Path(__file__).resolve().parents[1]


def read(path, default):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default


def main():
    base = ROOT / "runs"
    roots = [base / "upgrade_crossbench_20261029_r2", base / "upgrade_crossbench_20261029_r6"]
    rows = [row for root in roots for row in read(root / "finished.json", [])]
    bird = base / "upgrade_bird_sql_20261029_r1"
    report = {"light_planned_tasks_per_arm": 60, "spider_planned_tasks_per_arm": 4,
              "bird": {"benchmark": "BIRD-SQL, not BIRD-Interact", "tasks_per_arm": 6,
                       "state": read(bird / "progress.json", {"state": "offline_preflight"}),
                       "result": read(bird / "readout.json", {})}, "model_calls_in_report": 0}
    bird_closed = read(bird / "closed.json", {})
    if bird_closed:
        report["bird"]["state"]["state"] = "completed" if bird_closed.get("complete") else "stopped"
        report["bird"]["observed_shared_account_delta_usd"] = bird_closed.get("observed_shared_delta_usd")
        report["bird"]["account_snapshot_final_invoice"] = False
    final_account = read(bird / "final_account_snapshot.json", {})
    if final_account:
        report["bird"]["final_shared_account_snapshot"] = final_account
    bird_rows = read(bird / "finished.json", [])
    for arm in ("legacy", "adaptive_evidence"):
        result = report["bird"]["result"]
        if "arms" in result:
            ids = set(result["common_question_ids"])
            records = [row["record"] for row in bird_rows if row["arm"] == arm and row["valid"] and row["question_id"] in ids]
            result["arms"][arm]["common_returned_table_scored"] = sum(row.get("returned_table_match") is not None for row in records)
            result["arms"][arm]["repair_escalations"] = sum(bool((row.get("hybrid_metrics") or {}).get("escalated")) for row in records)
    for kind in ("light", "spider"):
        selected = [row for row in rows if row["kind"] == kind and row.get("phase") != "preflight"]
        seen = set()
        for row in selected:
            identity = (row["task"], row["arm"])
            if identity in seen:
                raise ValueError("Duplicate started outcome; no silent last/best answer selection")
            seen.add(identity)
        grouped = {arm: {row["task"]: row for row in selected if row["arm"] == arm and row["valid"]}
                   for arm in ("legacy", "adaptive_evidence")}
        common = sorted(set(grouped["legacy"]) & set(grouped["adaptive_evidence"]))
        report[kind] = {"common_valid_pairs": len(common), "per_arm": {
            arm: {"valid_completed": len(records), "correct": sum(row["correct"] for row in records.values()),
                  "common_valid_correct": sum(records[task]["correct"] for task in common),
                  "common_accuracy": sum(records[task]["correct"] for task in common) / len(common) if common else None,
                  "common_mean_seconds": statistics.mean(records[task]["seconds"] for task in common) if common and kind == "light" else None,
                  "common_model_calls": sum(records[task].get("calls", 0) for task in common) if kind == "light" else None}
            for arm, records in grouped.items()},
            "legacy_only_correct": [task for task in common if grouped["legacy"][task]["correct"] and not grouped["adaptive_evidence"][task]["correct"]],
            "adaptive_only_correct": [task for task in common if grouped["adaptive_evidence"][task]["correct"] and not grouped["legacy"][task]["correct"]]}
    # The earlier Spider pair was cancelled by an account-read guard. Do not
    # reinterpret its empty submissions as valid evidence of agent capability.
    report["spider_initial_activity_pair"] = "infrastructure_interrupted_excluded_both_arms"
    report["current_progress"] = read(roots[-1] / "progress.json", {})
    closed = read(roots[-1] / "closed.json", {})
    report["crossbench_account_window"] = {key: closed.get(key) for key in ("observed_account_delta_usd", "stop_reason")}
    destination = roots[-1] / "readout.json"
    destination.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({key: report[key] for key in ("light", "spider", "bird")}, ensure_ascii=False))


if __name__ == "__main__":
    main()
