"""One same-payload response diagnostic, never a task rerun or a scored answer."""

import argparse
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import runpy
import time

from runtime_common import AccountedTransport, audit, read, write
from run_comparison import quota


def main(run, recovered, output, transport_readiness=False):
    if output.exists():
        raise ValueError("Fresh one-shot diagnostic required; no retry")
    config = read(run / "runtime.json")
    proof, body = read(recovered / "recovery.json"), read(recovered / "payload.json")
    digest = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
    if (proof.get("canonical_payload_exact_match") is not True or proof.get("model_requests") != 0
            or digest != proof["expected_payload_sha256"] or body["model"] != config["model"]):
        raise ValueError("Exact original payload proof required")
    if any(hashlib.sha256(Path(name).read_bytes()).hexdigest() != expected
           for name, expected in proof["source_evidence_sha256"].items()):
        raise ValueError("Original diagnostic evidence changed")
    original = read(Path(proof["original_trial"]) / "record.json")
    initial_format_failure = 'valid JSON action object' in str(original.get('error'))
    transport_failure = False
    if transport_readiness:
        from revise_response_transport import task_processes
        prior = Path(proof['original_trial']) / 'agent/receipts.jsonl'
        receipts = [json.loads(line) for line in prior.read_text().splitlines() if line.strip()]
        transport_failure = (original.get('error_class') == 'infra_failure' and len(receipts) == 1
            and receipts[0].get('http_status') in {502, 503, 504, 524}
            and read(run / 'progress.json')['state'] == 'stopped'
            and not (run / 'coordinator.lock').exists() and not audit(run / 'trials')['unclosed']
            and not task_processes(run))
    if original.get('actions') or not (initial_format_failure or transport_failure):
        raise ValueError('Only a verified closed initial format or transport failure is eligible')
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        runpy.run_path(str(Path(config["repo"]) / "config.local.py"))
    opening = quota()
    if opening["available_usd"] < 50:
        raise ValueError("Diagnostic reserve unavailable")
    progress = read(run / "progress.json")
    output.mkdir(parents=True)
    write(output / "plan.json", {"kind": "one_shot_initial_transport_readiness_not_task_accuracy" if transport_readiness else "one_shot_initial_format_diagnostic_not_task_accuracy",
        "maximum_real_requests": 1, "automatic_retry": False, "scored_task": False,
        "model_output_executed": False, "observed_run_state": progress["state"],
        "concurrent_task_snapshot": progress["workers"], "opening_quota": opening,
        "canonical_payload_sha256": digest, "network_read_timeout_seconds": 90,
        "original_read_timeout_seconds": 600,
        "accounting_scope": "May overlap the live BIRD account window; do not add its observed delta to the main account delta.",
        "authorization_source": "active_goal_standing_small_diagnostic_permission"})
    transport = AccountedTransport(output / "agent", output, os.environ["BIRD_API_BASE"],
        os.environ["BIRD_API_KEY"], "agent", 1, proof["task_id"],
        "transport_readiness_probe" if transport_readiness else "initial_format_probe",
        capture_responses=True, detect_incomplete_responses=transport_readiness)
    started = time.monotonic()
    result = {"scored_task": False, "model_output_executed": False,
        "historical_scores_changed": False, "automatic_retry": False}
    try:
        response = transport.call(body, timeout=90)
        result["http_status"] = response.status_code
        result["response_model"] = response.json().get("model")
    except Exception as error:
        result["error_type"] = type(error).__name__
    result.update(seconds=time.monotonic() - started, accounting=audit(output))
    try:
        closing = quota()
        result.update(closing_quota=closing,
            observed_shared_account_movement_usd=(opening["available_units"] - closing["available_units"]) / 500000)
    except Exception as error:
        result["closing_account_error"] = type(error).__name__
    result["cost_limitation"] = "Account movement includes concurrent/delayed billing, not this one request's invoice. Unknown usage is not zero."
    write(output / "result.json", result)
    print(json.dumps(result), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    for name in ("run", "recovered", "output"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument('--transport-readiness', action='store_true')
    args = parser.parse_args()
    main(args.run.resolve(), args.recovered.resolve(), args.output.resolve(), args.transport_readiness)
