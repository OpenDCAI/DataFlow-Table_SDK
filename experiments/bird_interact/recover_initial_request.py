"""Recover an exact initial request offline; do not resend or score it."""

import argparse
import hashlib
import importlib.util
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import patch

from runtime_common import diagnostic_transport_options, read, write


class Captured(BaseException):
    pass


def main(run, trial, output):
    if output.exists():
        raise ValueError("Fresh reconstruction output required")
    config = read(run / "runtime.json")
    record = read(trial / "record.json")
    starts = [json.loads(line) for line in (trial / "agent/starts.jsonl").read_text().splitlines()]
    receipts = [json.loads(line) for line in (trial / "agent/receipts.jsonl").read_text().splitlines()]
    if (record.get("actions") or not starts or starts[0].get("request_number") != 1
            or not receipts or receipts[0]["attempt_id"] != starts[0]["attempt_id"]):
        raise ValueError("A closed zero-action trial with an initial dispatch is required")
    immutable = {str(path): hashlib.sha256(path.read_bytes()).hexdigest()
                 for path in (trial / "record.json", trial / "agent/starts.jsonl", trial / "agent/receipts.jsonl")}
    source = Path(config["source_root"]) / "sources" / record["metadata"]["arm"]
    source /= "tableflow/extraction/agents/interactive_sql_agent.py"
    immutable[str(source)] = hashlib.sha256(source.read_bytes()).hexdigest()
    output.mkdir(parents=True)
    report = {"kind": "offline_exact_initial_request_reconstruction", "model_requests": 0,
        "scored_task": False, "original_trial": str(trial), "task_id": record["task_id"],
        "source_evidence_sha256": immutable, "expected_payload_sha256": starts[0]["payload_sha256"]}
    sys.path.insert(0, str(Path(config["source_root"]) / "harness"))
    import bird_interact.services as services

    class ReplayClient:
        def __init__(self, urls): self.urls = urls
        def initialize(self, **unused): pass
        def cleanup(self, task_id): pass

    class CaptureTransport:
        def __init__(self, *unused, **ignored): self.used = 0

        def call(self, payload, timeout=600):
            self.used += 1
            body = json.loads(json.dumps(payload))
            if body.get("max_tokens") == 1200:
                body["max_tokens"] = 4000
            if diagnostic_transport_options(config).get('streaming'):
                body.update(stream=True, stream_options={'include_usage': True})
            digest = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
            report["actual_payload_sha256"] = digest
            report["canonical_payload_exact_match"] = digest == starts[0]["payload_sha256"]
            write(output / "payload.json", body)
            raise Captured()

    spec = importlib.util.spec_from_file_location("captured_bird_initial_job", run / "runtime/agent_job.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.AccountedTransport = CaptureTransport
    with (patch.object(services, "BirdServiceClient", ReplayClient),
          patch("requests.sessions.Session.send", side_effect=AssertionError("Offline replay forbids HTTP"))):
        try:
            module.main(SimpleNamespace(run_root=str(run), output=str(output / "scripted_worker"),
                task_id=record["task_id"], arm=record["metadata"]["arm"], worker=1, offline=False))
        except Captured:
            pass
    report["original_evidence_unchanged"] = all(
        hashlib.sha256(Path(name).read_bytes()).hexdigest() == expected for name, expected in immutable.items())
    write(output / "recovery.json", report)
    if not report.get("canonical_payload_exact_match") or not report["original_evidence_unchanged"]:
        raise ValueError("The failed initial request was not exactly reconstructed")
    print(json.dumps({key: report[key] for key in ("task_id", "model_requests", "canonical_payload_exact_match",
                                                 "original_evidence_unchanged", "scored_task")}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    for name in ("run", "trial", "output"):
        parser.add_argument("--" + name, type=Path, required=True)
    args = parser.parse_args()
    main(args.run.resolve(), args.trial.resolve(), args.output.resolve())
