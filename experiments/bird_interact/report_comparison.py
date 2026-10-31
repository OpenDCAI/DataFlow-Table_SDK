"""Read-only fixed-manifest statistics; no model calls or result replacement."""

import argparse
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import statistics


ARMS = ("control52", "current")
INFRA = {"infra_failure", "cleanup_failure"}


def read_jsonl_snapshot(raw):
    rows = []
    lines = raw.splitlines()
    incomplete_tail = False
    for index, line in enumerate(lines):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            if index != len(lines) - 1 or raw.endswith(b"\n"):
                raise ValueError("Malformed complete journal line")
            incomplete_tail = True
            continue
        if not isinstance(row, dict):
            raise ValueError("Expected a journal object")
        rows.append(row)
    return rows, incomplete_tail


def latency(records):
    values = sorted(float(row["elapsed_seconds"]) for row in records
                    if isinstance(row.get("elapsed_seconds"), (float, int))
                    and not isinstance(row["elapsed_seconds"], bool)
                    and math.isfinite(row["elapsed_seconds"]) and row["elapsed_seconds"] >= 0)

    def quantile(fraction):
        position = (len(values) - 1) * fraction
        lower = int(position)
        upper = min(lower + 1, len(values) - 1)
        return values[lower] + (values[upper] - values[lower]) * (position - lower)

    return {"measured": len(values), "unknown": len(records) - len(values),
            "mean_seconds": statistics.mean(values) if values else None,
            "p50_seconds": quantile(0.5) if values else None,
            "p90_seconds": quantile(0.9) if values else None,
            "percentile_method": "linear_interpolation"}


def summarize(entries, task_ids):
    if len(task_ids) != len(set(task_ids)) or not task_ids:
        raise ValueError("Distinct fixed task ids required")
    selected, attempts = {}, Counter()
    valid_extras = []
    for entry in entries:
        arm, task = entry["arm"], entry["task_id"]
        record = entry["record"]
        if arm not in ARMS or task not in task_ids or record.get("task_id") != task:
            raise ValueError("Record does not belong to this comparison manifest")
        if record.get("error_class") not in {None, "agent_failure", *INFRA}:
            raise ValueError("Unclassified outcome; do not silently call it valid")
        for field in ("phase1_passed", "phase2_passed"):
            if type(record.get(field)) is not bool:
                raise ValueError("Explicit boolean score required")
        identity = arm, task
        attempts[identity] += 1
        prior = selected.get(identity)
        if prior is None or prior["record"].get("error_class") in INFRA:
            selected[identity] = entry
        elif record.get("error_class") not in INFRA:
            valid_extras.append({"arm": arm, "task_id": task, "attempt": entry.get("attempt")})
    arms = {}
    for arm in ARMS:
        canonical = [entry["record"] for (a, _), entry in selected.items() if a == arm]
        valid = [r for r in canonical if r.get("error_class") not in INFRA]
        partial = [r for r in canonical if r.get("error_class") in INFRA]
        p1 = sum(r["phase1_passed"] for r in valid)
        p2 = sum(r["phase2_passed"] for r in valid)
        arms[arm] = {"fixed_tasks": len(task_ids), "attempts": sum(n for (a, _), n in attempts.items() if a == arm),
            "scanned_identities": len(canonical), "valid_outcomes": len(valid),
            "infra_unscored": len(canonical) - len(valid), "not_yet_scanned": len(task_ids) - len(canonical),
            "p1_count": p1, "p2_count": p2,
            "accepted_p1_in_infra_partial_records": sum(r["phase1_passed"] for r in partial),
            "accepted_p2_in_infra_partial_records": sum(r["phase2_passed"] for r in partial),
            "p1_rate_valid": p1 / len(valid) if valid else None,
            "p2_rate_valid": p2 / len(valid) if valid else None,
            "p1_confirmed_fixed_set_lower_bound": p1 / len(task_ids),
            "p2_confirmed_fixed_set_lower_bound": p2 / len(task_ids),
            "reward_sum_valid": sum(float(r["total_reward"]) for r in valid),
            "mean_reward_valid": statistics.mean(float(r["total_reward"]) for r in valid) if valid else None,
            "agent_failures": sum(r.get("error_class") == "agent_failure" for r in valid),
            "valid_latency": latency(valid)}
    common = [task for task in task_ids if all(
        (arm, task) in selected and selected[(arm, task)]["record"].get("error_class") not in INFRA
        for arm in ARMS)]
    paired = {"tasks": len(common), "task_ids": common}
    for field in ("phase1_passed", "phase2_passed"):
        matrix = Counter()
        for task in common:
            left, right = (selected[(arm, task)]["record"][field] for arm in ARMS)
            matrix["both_correct" if left and right else "control_only" if left else "current_only" if right else "both_wrong"] += 1
        paired[field] = {name: matrix[name] for name in ("both_correct", "control_only", "current_only", "both_wrong")}
    paired["valid_latency"] = {arm: latency([selected[(arm, task)]["record"] for task in common]) for arm in ARMS}
    return {"fixed_tasks_per_arm": len(task_ids), "arms": arms, "common_valid_pairs": paired,
        "selection_policy": "first valid outcome; latest infra only when no valid outcome exists",
        "partial_phase_policy": "Accepted phases in infra records are shown separately, never merged into a valid paired task outcome.",
        "additional_valid_attempts_ignored": valid_extras,
        "not_a_final_quality_claim": any(arms[arm]["valid_outcomes"] != len(task_ids) for arm in ARMS)}


def main(run_dir, output):
    if output.exists() or output.resolve().is_relative_to(run_dir.resolve()):
        raise ValueError("Fresh report outside the active run directory required")
    config_raw = (run_dir / "runtime.json").read_bytes()
    config = json.loads(config_raw)
    task_ids = config["task_ids"]
    if len(task_ids) != 300:
        raise ValueError("The full fixed300 comparison is required")
    prepared = Path(config["source_root"])
    hashes = json.loads((prepared / "freeze_hashes.json").read_bytes())
    for name, expected in hashes.items():
        if hashlib.sha256((prepared / name).read_bytes()).hexdigest() != expected:
            raise ValueError("Frozen source preparation changed: " + name)
    runtime_hashes = json.loads((run_dir / "runtime_hashes.json").read_bytes())
    for name, expected in runtime_hashes.items():
        if hashlib.sha256((run_dir / name).read_bytes()).hexdigest() != expected:
            raise ValueError("Audited active runtime changed: " + name)
    raw = (run_dir / "records.jsonl").read_bytes()
    entries, partial = read_jsonl_snapshot(raw)
    progress_raw = (run_dir / "progress.json").read_bytes()
    progress = json.loads(progress_raw)
    report = summarize(entries, task_ids)
    report.update(time_utc=datetime.now(timezone.utc).isoformat(), model_requests=0,
        frozen_preparation_files_verified=len(hashes), journal_incomplete_tail_ignored=partial,
        frozen_runtime_files_verified=len(runtime_hashes),
        journal_snapshot_sha256=hashlib.sha256(raw).hexdigest(), runtime_config_sha256=hashlib.sha256(config_raw).hexdigest(),
        coordinator_snapshot_time_utc=progress["time_utc"], coordinator_state=progress["state"],
        accounting_from_coordinator_snapshot=progress.get("accounting"),
        quota_from_coordinator_snapshot=progress.get("quota"),
        observed_account_deduction_from_coordinator=progress.get("observed_cost_usd"),
        accounting_limitation="Live snapshots are not request-level invoice reconciliation; unknown usage is not zero. Account movement may include shared/delayed charges.")
    output.mkdir(parents=True)
    for name, data in (("records.snapshot.jsonl", raw), ("runtime.snapshot.json", config_raw),
                       ("progress.snapshot.json", progress_raw)):
        (output / name).write_bytes(data)
    (output / "report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"output": str(output), "model_requests": 0,
        "valid_outcomes": {arm: report["arms"][arm]["valid_outcomes"] for arm in ARMS},
        "common_valid_pairs": report["common_valid_pairs"]["tasks"],
        "final_comparison_complete": not report["not_a_final_quality_claim"]}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--run-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    main(args.run_dir.resolve(), args.output.resolve())
