from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any


PACKAGE_ROOT = Path(__file__).resolve().parent


def _detect_repo_root() -> Path:
    """Prefer the bundled runtime when this folder is used standalone."""

    override = os.getenv("DF_SDK_CC_REPO_ROOT")
    if override:
        return Path(override).resolve()
    if (PACKAGE_ROOT / "tableflows").is_dir() and (PACKAGE_ROOT / "tableagent").is_dir():
        return PACKAGE_ROOT
    return PACKAGE_ROOT.parents[0]


REPO_ROOT = _detect_repo_root()


DATASET_PRESETS: dict[str, dict[str, Any]] = {
    "ritbench": {
        "input_path": "data/RITBench_sample",
        "output_prefix": "sdk_cc_rit",
        "trajectory_dir": "trajectories/sdk_cc_rit",
        "excel_recalc": False,
        "task_id_width": 3,
    },
    "spreadsheetbench": {
        "input_path": "data/SpreadsheetBench_verified_400_public",
        "output_prefix": "sdk_cc_spreadsheet",
        "trajectory_dir": "trajectories/sdk_cc_spreadsheet",
        "excel_recalc": True,
        "task_id_width": 4,
    },
}


def _bool_env(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class ProcessingSDKCCConfig:
    """Runtime knobs for the SDK-only processing route.

    The config mirrors environment variables consumed by
    ``tableflows.processing.sdk_runtime`` and by the existing processing CLI.
    """

    dataset: str = "ritbench"
    input_path: str = DATASET_PRESETS["ritbench"]["input_path"]
    output_prefix: str = DATASET_PRESETS["ritbench"]["output_prefix"]
    trajectory_dir: str = DATASET_PRESETS["ritbench"]["trajectory_dir"]
    model: str = "claude-sonnet-4-6-thinking"
    api_url: str = "http://127.0.0.1:18080/v1/messages"
    api_key: str = ""
    fallback_model: str = ""
    effort: str = "low"
    max_turns: int = 24
    subagent_max_turns: int = 10
    repair_rounds: int = 1
    max_repeated_semantic_blockers: int = 1
    compact_context: bool = True
    stable_python_sandbox: bool = True
    explicit_subagent_prepass: bool = True
    excel_recalc: bool = False
    score_threshold: float = 0.999
    task_timeout_sec: int = 1800
    dry_run: bool = False

    @classmethod
    def for_dataset(cls, dataset: str, **overrides: Any) -> "ProcessingSDKCCConfig":
        preset = DATASET_PRESETS.get(dataset)
        if preset is None:
            raise ValueError(f"unknown dataset preset: {dataset}")
        values = {
            "dataset": dataset,
            "input_path": preset["input_path"],
            "output_prefix": preset["output_prefix"],
            "trajectory_dir": preset["trajectory_dir"],
            "excel_recalc": bool(preset["excel_recalc"]),
        }
        values.update(overrides)
        return cls(**values)

    @classmethod
    def from_env(cls, dataset: str = "ritbench", **overrides: Any) -> "ProcessingSDKCCConfig":
        preset = DATASET_PRESETS.get(dataset)
        if preset is None:
            raise ValueError(f"unknown dataset preset: {dataset}")
        values: dict[str, Any] = {
            "dataset": dataset,
            "input_path": os.getenv("DF_SDK_CC_INPUT_PATH", str(preset["input_path"])),
            "output_prefix": os.getenv("DF_SDK_CC_OUTPUT_PREFIX", str(preset["output_prefix"])),
            "trajectory_dir": os.getenv("DF_SDK_CC_TRAJECTORY_DIR", str(preset["trajectory_dir"])),
            "model": os.getenv("DF_PROCESSING_SDK_MODEL", "claude-sonnet-4-6-thinking"),
            "api_url": os.getenv("DF_API_URL", "http://127.0.0.1:18080/v1/messages"),
            "api_key": os.getenv("DF_API_KEY", ""),
            "fallback_model": os.getenv("DF_PROCESSING_SDK_FALLBACK_MODEL", ""),
            "effort": os.getenv("DF_PROCESSING_SDK_EFFORT", "low"),
            "max_turns": int(os.getenv("DF_PROCESSING_SDK_MAX_TURNS", "24")),
            "subagent_max_turns": int(os.getenv("DF_PROCESSING_SDK_SUBAGENT_MAX_TURNS", "10")),
            "repair_rounds": int(os.getenv("DF_PROCESSING_SDK_REPAIR_ROUNDS", "1")),
            "max_repeated_semantic_blockers": int(
                os.getenv("DF_PROCESSING_SDK_MAX_REPEATED_SEMANTIC_BLOCKERS", "1")
            ),
            "compact_context": _bool_env("DF_PROCESSING_SDK_COMPACT_CONTEXT", True),
            "stable_python_sandbox": _bool_env("DF_PROCESSING_STABLE_SANDBOX", True),
            "explicit_subagent_prepass": _bool_env("DF_PROCESSING_SDK_EXPLICIT_SUBAGENT_PREPASS", True),
            "excel_recalc": _bool_env("DF_SPREADSHEET_EXCEL_RECALC", bool(preset["excel_recalc"])),
            "score_threshold": float(os.getenv("DF_SDK_CC_SCORE_THRESHOLD", "0.999")),
            "task_timeout_sec": int(os.getenv("DF_SDK_CC_TASK_TIMEOUT_SEC", "1800")),
            "dry_run": _bool_env("DF_SDK_CC_DRY_RUN", False),
        }
        values.update(overrides)
        return cls(**values)

    @property
    def dataset_label(self) -> str:
        return Path(str(self.input_path)).name

    @property
    def expected_output_root(self) -> Path:
        output_root = f"{self.output_prefix}_{self.model}_{self.dataset_label}_rag"
        return REPO_ROOT / "outcomes" / output_root

    def to_runtime_env(self) -> dict[str, str]:
        env = os.environ.copy()
        env["DF_API_URL"] = self.api_url
        if self.api_key:
            env["DF_API_KEY"] = self.api_key
        if self.fallback_model:
            env["DF_PROCESSING_SDK_FALLBACK_MODEL"] = self.fallback_model
        env["DF_PROCESSING_SDK_MODEL"] = self.model
        env["DF_PROCESSING_SDK_EFFORT"] = self.effort
        env["DF_PROCESSING_SDK_MAX_TURNS"] = str(self.max_turns)
        env["DF_PROCESSING_SDK_SUBAGENT_MAX_TURNS"] = str(self.subagent_max_turns)
        env["DF_PROCESSING_SDK_REPAIR_ROUNDS"] = str(self.repair_rounds)
        env["DF_PROCESSING_SDK_MAX_REPEATED_SEMANTIC_BLOCKERS"] = str(
            self.max_repeated_semantic_blockers
        )
        env["DF_PROCESSING_SDK_COMPACT_CONTEXT"] = "1" if self.compact_context else "0"
        env["DF_PROCESSING_STABLE_SANDBOX"] = "1" if self.stable_python_sandbox else "0"
        env["DF_PROCESSING_SDK_EXPLICIT_SUBAGENT_PREPASS"] = (
            "1" if self.explicit_subagent_prepass else "0"
        )
        env["DF_SPREADSHEET_EXCEL_RECALC"] = "1" if self.excel_recalc else "0"
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUTF8"] = "1"
        return env
