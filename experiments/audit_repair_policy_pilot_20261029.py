"""Reconcile saved attempts and replay the actual SDK tool choices offline."""

import argparse
import hashlib
import json
from pathlib import Path
import shutil
from unittest.mock import patch

from tableflow.extraction.agents.repair_agent import ClaudeRepairAgent
from tableflow.extraction.agents.hybrid_sql_agent import HybridSQLAgent
from tableflow.extraction.config import ExtractionConfig
from tableflow.extraction.core.output_contract import normalize_output_contract, output_contract_documentation, validate_output_contract
from tableflow.extraction.tools.core_tools import CoreToolContext
from tableflow.extraction.tools.repair_tools import RepairToolContext


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def rows(root):
    return [json.loads(line) for file in root.glob("*.jsonl") for line in file.read_text(encoding="utf-8").splitlines()]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--live-name", choices=["live_sdk", "semantic_live_sdk"], default="live_sdk")
    args = parser.parse_args()
    root = args.output.resolve()
    live = root / args.live_name
    label = "semantic_" if args.live_name == "semantic_live_sdk" else ""
    manifest, results = read(live / "manifest.json"), read(live / "results.json")
    starts, receipts = rows(live / "attempt-starts"), rows(live / "usage-ledger")
    ids, ended = [row["attempt_id"] for row in starts], [row["attempt_id"] for row in receipts]
    assert len(set(ids)) == len(ids) and len(set(ended)) == len(ended)
    replay = []
    with patch("requests.sessions.Session.request", side_effect=AssertionError("Offline replay forbids network")):
        for result in results:
            case = next(case for case in manifest["cases"] if case["id"] == result["case"])
            path = live / (case["id"] + ".csv")
            assert path.read_text(encoding="utf-8") == case["csv"]
            specs = [{"name": "items", "type": "csv", "connection_config": {"table_name": "items", "file_path": str(path)}}]
            contract = normalize_output_contract(case["contract"])
            docs = output_contract_documentation("", contract)
            core = CoreToolContext(question=case["question"], datasource_specs=specs,
                required_columns=case["required"], semantic_context=docs,
                semantic_observation_mode="review" if manifest.get("suite") == "semantic" else "off")
            core.execute_sql(case["sql"])
            fast = {"success": core.last_success is not None, "last_sql": case["sql"], "error": core.last_error,
                    "query_result_data": core.last_success, "sql_history": core.sql_history}
            if not result["result"]["hybrid_metrics"]["escalated"]:
                final = fast
            else:
                context = RepairToolContext(question=case["question"], datasource_specs=specs,
                    required_columns=case["required"], semantic_context=docs, fast_result=fast,
                    escalation_reasons=result["result"]["hybrid_metrics"]["escalation_reasons"],
                    config=ExtractionConfig(repair_policy_mode=result["arm"], repair_max_evidence_calls=2))
                context.try_mechanical_repair()
                first, _ = ClaudeRepairAgent._precompute_evidence(context)
                for index, event in enumerate(result["result"]["tool_call_history"]):
                    name, args = event["tool"], event["args"]
                    if index == 0 and name == first:
                        continue
                    if name == "submit_repair":
                        context.submit_repair(args["sql"], args["failure_hypothesis"], args.get("changed_assumption", ""))
                    elif name == "submit_candidate":
                        context.submit_candidate(args["candidate_id"], args["failure_hypothesis"], args.get("changed_assumption", ""))
                    elif name == "accept_empty_result":
                        context.accept_empty_result(args["rationale"])
                    elif name == "accept_observed_result":
                        context.accept_observed_result(args["rationale"])
                    elif name == "explain_empty_result":
                        context.explain_empty_result(args.get("sql", context.packet.normalized_sql))
                    elif name == "inspect_repair_evidence":
                        context.inspect_repair_evidence(args.get("focus", "failure"))
                    else:
                        getattr(context, name)()
                final = context.result_payload()
            check = validate_output_contract(final.get("query_result_data"), contract)
            correct = bool(final.get("success") and check["status"] not in {"violated", "unverified"}
                and sorted(final.get("query_result_data", {}).get("data", []), key=str) == sorted(case["expected"], key=str))
            replay.append({"case": case["id"], "arm": result["arm"], "correct": correct,
                           "matches_live": correct == result["correct"], "model_calls": 0})
    source = root / (label + "candidate_source_final")
    if not source.exists():
        shutil.copytree(Path(__file__).resolve().parents[1] / "src/tableflow/extraction", source,
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    accounting = read(live / "accounting.json")
    summary = {"kind": manifest["kind"], "formal_benchmark_score": None,
        "requests_started": len(starts), "receipts": len(receipts), "unfinished_ids": sorted(set(ids) - set(ended)),
        "unknown_usage_receipts": sum(not row.get("usage_known") for row in receipts),
        "http_errors": sum(row.get("http_status") != 200 for row in receipts),
        "input_tokens": sum(int((row.get("usage") or {}).get("prompt_tokens") or 0) for row in receipts),
        "output_tokens": sum(int((row.get("usage") or {}).get("completion_tokens") or 0) for row in receipts),
        "cached_input_tokens": sum(int(((row.get("usage") or {}).get("prompt_tokens_details") or {}).get("cached_tokens") or 0) for row in receipts),
        "observed_account_delta_usd": accounting["observed_account_delta_usd"],
        "scores": {arm: {"correct": sum(row["correct"] for row in results if row["arm"] == arm),
            "cases": sum(row["arm"] == arm for row in results),
            "actual_calls": sum(row["actual_calls"] for row in results if row["arm"] == arm)} for arm in manifest["arms"]},
        "offline_actual_tool_replay": replay,
        "candidate_source_sha256": {str(file.relative_to(source)): hashlib.sha256(file.read_bytes()).hexdigest()
                                    for file in source.rglob("*.py")}}
    assert all(row["matches_live"] for row in replay)
    if label:
        integration = ["src/tableflow/system/stages.py", "src/tableflow/system/stage_tools.py",
                "packages/tableflow-bench/extraction/src/extraction/spider2_dbt/runner.py",
                "packages/tableflow-bench/extraction/src/extraction/spider2_dbt/module_adapter.py"]
        summary["integration_sha256"] = {}
        for name in integration:
            original = Path(__file__).resolve().parents[1] / name
            frozen = root / "semantic_integration_source" / name
            frozen.parent.mkdir(parents=True, exist_ok=True)
            if frozen.exists() and frozen.read_bytes() != original.read_bytes():
                raise ValueError("Integration snapshot changed; use a fresh versioned snapshot")
            if not frozen.exists():
                shutil.copy2(original, frozen)
            summary["integration_sha256"][name] = hashlib.sha256(frozen.read_bytes()).hexdigest()
    (root / (label + "summary.json")).write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({key: summary[key] for key in ("scores", "requests_started", "unknown_usage_receipts",
        "input_tokens", "output_tokens", "observed_account_delta_usd")}))


if __name__ == "__main__":
    main()
