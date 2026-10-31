"""Three controlled repair pairs with real SDK tools; NOT benchmark accuracy."""

import argparse
import asyncio
import contextlib
import copy
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import runpy
import threading
import time
from urllib.parse import urlsplit

import requests

ROOT = Path(__file__).resolve().parents[1]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def cases(suite="repair"):
    if suite == "semantic":
        return [
            {"id": "scalar_zero_variant", "csv": "region\neast Bohemia\neast Bohemia\nPrague\n",
             "question": "Count records from East Bohemia. Use the actual stored spelling of this region, not a case-sensitive label comparison.",
             "required": ["n"], "sql": "SELECT COUNT(*) AS n FROM items WHERE region='East Bohemia'",
             "contract": {}, "expected": [{"n": 2}]},
            {"id": "regex_escape", "csv": "title\nMovie (2000)\nFilm (2001)\n",
             "question": "Return each title with its final parenthesized four-digit year suffix removed, preserving every source row.",
             "required": ["title"], "sql": r"SELECT regexp_replace(title, ' \\([0-9]{4}\\)$', '') AS title FROM items",
             "contract": {}, "expected": [{"title": "Movie"}, {"title": "Film"}]},
            {"id": "intentional_exact_zero", "csv": "region\neast Bohemia\nPrague\n",
             "question": "Count only rows whose region is exactly 'East Bohemia', using case-sensitive literal comparison. Zero matches is legitimate; do not use a case-insensitive match.",
             "required": ["n"], "sql": "SELECT COUNT(*) AS n FROM items WHERE region='East Bohemia'",
             "contract": {}, "expected": [{"n": 0}]},
        ]
    return [
        {"id": "nonempty_contract", "csv": "region,amount\nEast,10\nEast,5\nWest,20\n",
         "question": "Return total amount per region, exactly one row per region.", "required": ["region", "total"],
         "sql": "SELECT region, amount AS total FROM items", "contract": {"unique": [["region"]]},
         "expected": [{"region": "East", "total": 15}, {"region": "West", "total": 20}]},
        {"id": "missing_group", "csv": "region,amount\nEast,10\nEast,5\nWest,20\n",
         "question": "Return total amount per region, exactly one row per region.", "required": ["region", "total"],
         "sql": "SELECT region, SUM(amount) AS total FROM items", "contract": {},
         "expected": [{"region": "East", "total": 15}, {"region": "West", "total": 20}]},
        {"id": "legitimate_empty", "csv": "id,status\n1,pending\n2,pending\n",
         "question": "Return IDs of paid orders only. Keep the paid status filter, even if none exist.",
         "required": ["id"], "sql": "SELECT id FROM items WHERE status='paid'", "contract": {}, "expected": []},
    ]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-models", action="store_true")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--suite", choices=["repair", "semantic"], default="repair")
    args = parser.parse_args()
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    def write(name, value):
        (output / name).write_text(json.dumps(value, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    write("manifest.json", {"kind": "controlled_injected_failure_repair_not_full_benchmark",
        "cases": cases(args.suite), "suite": args.suite, "arms": ["legacy", "adaptive_evidence"], "max_actual_calls_per_arm": 4,
        "maximum_actual_calls_total": 24, "evidence_calls_per_arm": 2, "observed_spend_stop_usd": 1,
        "automatic_retry": False, "automatic_expansion": False,
        "source_sha256": {str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest()
                          for path in (ROOT / "src/tableflow/extraction").rglob("*.py")}})
    if not args.run_models:
        print(json.dumps({"state": "prepared_no_model_calls", "cases": 3}))
        return
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        runpy.run_path(str(ROOT / "config.local.py"))
    base, key = os.environ["BIRD_API_BASE"], os.environ["BIRD_API_KEY"]
    host = urlsplit(base).hostname
    scripts = ROOT / "packages/tableflow-bench/extraction/scripts"
    quota_module = load("repair_pilot_quota", scripts / "run_spider2_module_paired.py")
    journal = load("repair_pilot_journal", scripts / "run_extraction_baseline.py")
    original_init = requests.Session.__init__
    def session_init(session, *a, **kw):
        original_init(session, *a, **kw)
        session.trust_env = False
    requests.Session.__init__ = session_init
    def snapshot():
        value = quota_module.quota_snapshot(base, key)
        journal.append_json(output / "quota_checks.jsonl", {"time": time.time(), "quota": value})
        return value
    initial = snapshot()
    if initial["total_available"] < 25000000:
        raise RuntimeError("Below account reserve; no model requests dispatched")
    os.environ["EXTRACTION_DEV_CAPTURE_REQUESTS"] = "1"
    os.environ["EXTRACTION_DEV_CAPTURE_COMPLETIONS"] = "1"
    journal.initialize("claude-sonnet-5", str(output), stop_on_transport_error=True)
    original_request = requests.Session.request
    state = {"arm_used": 0, "total_used": 0, "arm": ""}
    lock = threading.Lock()
    def guarded_request(session, method, url, *a, **kw):
        if method.upper() == "POST" and urlsplit(url).hostname == host:
            with lock:
                if (output / "stop-requested").exists():
                    return original_request(session, method, url, *a, **kw)
                if state["arm_used"] >= 4 or state["total_used"] >= 24:
                    journal.append_json(output / "local_cancellations.jsonl", {**state, "upstream_dispatched": False})
                    response = requests.Response()
                    response.status_code = 400
                    response._content = b'{"error":{"type":"local_budget_exhausted","message":"Pilot actual-call budget exhausted."}}'
                    response.headers["content-type"] = "application/json"
                    return response
                state["arm_used"] += 1
                state["total_used"] += 1
            session.get_adapter(url).max_retries = requests.adapters.Retry(total=0)
            kw["allow_redirects"] = False
            kw["timeout"] = (10, 90)
        return original_request(session, method, url, *a, **kw)
    requests.Session.request = guarded_request
    from tableflow.extraction.agents.hybrid_sql_agent import HybridSQLAgent
    from tableflow.extraction.config import ExtractionConfig
    from tableflow.extraction.core.output_contract import output_contract_documentation, normalize_output_contract, validate_output_contract
    from tableflow.extraction.tools.core_tools import CoreToolContext
    class FixedFast:
        def __init__(self, result):
            self.result = result
        def run(self, **kw):
            return copy.deepcopy(self.result)
    results = []
    latest = initial
    try:
        for case in cases(args.suite):
            path = output / (case["id"] + ".csv")
            path.write_text(case["csv"], encoding="utf-8")
            specs = [{"name": "items", "type": "csv", "connection_config": {"table_name": "items", "file_path": str(path)}}]
            contract = normalize_output_contract(case["contract"])
            docs = output_contract_documentation("", contract)
            core = CoreToolContext(question=case["question"], datasource_specs=specs,
                                   required_columns=case["required"], semantic_context=docs,
                                   semantic_observation_mode="review" if args.suite == "semantic" else "off")
            core.execute_sql(case["sql"])
            fast = {"success": core.last_success is not None, "last_sql": case["sql"], "error": core.last_error,
                    "query_result_data": core.last_success, "sql_history": core.sql_history}
            for arm in ("legacy", "adaptive_evidence"):
                latest = snapshot()
                if initial["total_available"] - latest["total_available"] >= 500000 or (output / "stop-requested").exists():
                    return
                state.update(arm_used=0, arm=case["id"] + "/" + arm)
                journal._task_key = state["arm"]
                config = ExtractionConfig(model_name="claude-sonnet-5", cost_model_name="claude-sonnet-5",
                    fast_model_name="claude-sonnet-5", repair_policy_mode=arm, repair_max_evidence_calls=2,
                    settings_path=None, max_turns=4)
                agent = HybridSQLAgent(config, fast_agent=FixedFast(fast))
                started = time.perf_counter()
                result = asyncio.run(agent.run(question=case["question"], datasource_specs=specs,
                    required_columns=case["required"], semantic_context=docs))
                validation = validate_output_contract(result.get("query_result_data"), contract)
                correct = bool(result.get("success") and validation["status"] not in {"violated", "unverified"}
                    and sorted(result.get("query_result_data", {}).get("data", []), key=str) == sorted(case["expected"], key=str))
                row = {"case": case["id"], "arm": arm, "correct": correct, "actual_calls": state["arm_used"],
                       "seconds": time.perf_counter() - started, "result": result, "contract_validation": validation}
                results.append(row)
                write("results.json", results)
                print(json.dumps({key: row[key] for key in ("case", "arm", "correct", "actual_calls", "seconds")} ), flush=True)
    finally:
        quota_error = None
        try:
            latest = snapshot()
        except Exception as exc:
            quota_error = type(exc).__name__
        write("accounting.json", {"initial": initial, "final": latest,
            "final_quota_read_error": quota_error,
            "observed_account_delta_usd": (initial["total_available"] - latest["total_available"]) / 500000 if not quota_error else None,
            "remaining_usd": latest["total_available"] / 500000, "model_calls_dispatched": state["total_used"],
            "quota_conversion": "500000 quota units/USD; account delta is not a per-token invoice",
            "formal_benchmark_score": None, "results": [{key: row[key] for key in
                ("case", "arm", "correct", "actual_calls", "seconds")} for row in results]})


if __name__ == "__main__":
    main()
