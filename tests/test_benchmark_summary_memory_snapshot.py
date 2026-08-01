from __future__ import annotations

import argparse
import json
from pathlib import Path

from processing_sdk_cc.internal.bench.run_benchmark_smoke import write_provider_blocked_summary
from processing_sdk_cc.internal.config import ProcessingClaudeSDKConfig
from processing_sdk_cc.internal.runtime.memory_snapshot import build_memory_snapshot


def test_provider_blocked_summary_records_memory_snapshot(tmp_path: Path) -> None:
    config = ProcessingClaudeSDKConfig(model_name="test-model", output_root=tmp_path)
    snapshot = build_memory_snapshot()

    summary = write_provider_blocked_summary(
        out_root=tmp_path / "run",
        dataset="ritbench",
        args=argparse.Namespace(fresh_online=False),
        config=config,
        task_ids=["T001", "T002"],
        provider_preflight={"ready": False, "status": "api_key_not_set"},
        memory_snapshot=snapshot,
    )

    assert summary["provider_blocked"] is True
    assert summary["memory_snapshot"]["combined_hash"] == snapshot["combined_hash"]
    path = tmp_path / "run" / "ritbench" / "summary.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["memory_snapshot"]["counts"]["public_evidence_aliases"] >= 1
