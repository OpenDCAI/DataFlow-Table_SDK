"""Shared configuration for the DataSpace × TableFlow evaluation pipeline."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

# One gateway for all three systems (OpenAI- and Anthropic-compatible).
GATEWAY_BASE_URL = os.environ.get("DS_GATEWAY_BASE_URL", "http://39.96.222.203:3000/v1")
GATEWAY_API_KEY = os.environ.get(
    "DS_GATEWAY_API_KEY", "sk-jec0dWY6gDT7WhlDDpShgcChXdGGFDj0fEUS1tD6fGlyTKXn"
)
MODEL_NAME = os.environ.get("DS_MODEL", "claude-sonnet-5")

# Sonnet list prices (USD per million tokens).
PRICE_INPUT_PER_MTOK = 3.0
PRICE_OUTPUT_PER_MTOK = 15.0
PRICE_CACHE_READ_PER_MTOK = 0.30
PRICE_CACHE_WRITE_PER_MTOK = 3.75

# DataSpace task wall-clock limit (benchmark default: 1800s). Applies to all
# three systems so the comparison is fair.
TASK_TIMEOUT_SEC = int(os.environ.get("DS_TASK_TIMEOUT_SEC", "1800"))

# Infrastructure retry policy. A task outcome must reflect the agent's own
# merit: API failures (5xx/timeout/overload/network) never finalize a task.
MAX_INFRA_RETRIES = int(os.environ.get("DS_MAX_INFRA_RETRIES", "5"))
INFRA_RETRY_BACKOFF_SEC = 15.0

# Concurrency per system (each system runs its own batch sequentially over
# tasks; this caps parallel tasks inside one system's batch).
BATCH_CONCURRENCY = int(os.environ.get("DS_BATCH_CONCURRENCY", "4"))

# Pipeline root (repo layout anchor): <repo>/packages/tableflow-bench/pipeline.
PIPELINE_ROOT = Path(__file__).resolve().parent.parent
REPO_ROOT = PIPELINE_ROOT.parent.parent.parent


@dataclass
class TaskPaths:
    """Resolved locations for one DataSpace task."""

    task_id: str
    task_dir: Path          # input/task_N with task.json + context/
    context_dir: Path       # input/task_N/context
    gold_csv: Path | None   # output/task_N/gold.csv when public
    config_json: Path | None  # evaluation/configs/task_N.json when public


def load_task_json(task_dir: Path) -> dict:
    import json

    return json.loads((task_dir / "task.json").read_text(encoding="utf-8"))


def default_run_root() -> Path:
    return PIPELINE_ROOT / "runs"
