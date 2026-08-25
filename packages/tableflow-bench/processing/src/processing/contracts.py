from __future__ import annotations

import hashlib
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal

import yaml


CATEGORIES = ("Debugging", "Financial_Model", "Template", "Visualization")
NON_VISUAL_CATEGORIES = ("Debugging", "Financial_Model", "Template")
BACKENDS = ("our", "claude_code", "codex")
PROMPT_CONTRACT_VERSION = "spreadsheetbench2.official-instance-template.v1"
PROMPT_TRANSPORT = "utf-8-lf"
DEFAULT_MODEL = "claude-sonnet-5"

RunStatus = Literal["completed", "agent_failure", "infra_failure"]


@dataclass(frozen=True)
class OracleSpec:
    gold_path: Path
    answer_position: str | None
    criteria: tuple[dict[str, Any], ...]


@dataclass(frozen=True)
class BenchmarkCase:
    category: str
    source_id: str
    instruction: str
    input_path: Path
    category_root: Path
    oracle: OracleSpec

    @property
    def uid(self) -> str:
        return f"{self.category}/{self.source_id}"

    @property
    def opaque_id(self) -> str:
        digest = hashlib.sha256(self.uid.encode("utf-8")).hexdigest()[:24]
        return f"task-{digest}"

    @property
    def official_output_name(self) -> str:
        return f"{self.source_id}_output.xlsx"


@dataclass(frozen=True)
class PublicWorkspace:
    root: Path
    input_path: Path
    output_path: Path


@dataclass(frozen=True)
class PublicTaskCase:
    """Generation-time task fields; deliberately excludes all oracle data."""

    instruction: str
    opaque_id: str


@dataclass(frozen=True)
class AdapterRequest:
    case: PublicTaskCase
    workspace: PublicWorkspace
    tool_bin: Path
    prompt: str | None
    log_dir: Path
    model: str
    base_url: str
    api_key: str
    timeout_sec: int
    context_window: int
    model_call_limit: int = 50


@dataclass
class UsageMetrics:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    reported_cost_usd: float | None = None


@dataclass
class AdapterOutcome:
    status: RunStatus
    duration_sec: float
    output_path: str | None = None
    usage: UsageMetrics = field(default_factory=UsageMetrics)
    return_code: int | None = None
    retryable: bool = False
    error: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class AttemptRecord:
    schema_version: str
    run_id: str
    backend: str
    model: str
    prompt_contract: str
    task_uid: str
    category: str
    source_id: str
    opaque_id: str
    attempt: int
    status: RunStatus
    retryable: bool
    duration_sec: float
    output_path: str | None
    usage: UsageMetrics
    return_code: int | None
    error: str | None
    started_at: str
    finished_at: str
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def render_public_prompt(case: BenchmarkCase) -> str:
    """Render the released SpreadsheetBench 2 instance template verbatim."""

    config_path, config = _official_agent_config(case)
    try:
        template = config["agent"]["templates"]["instance_template"]
    except (KeyError, TypeError) as exc:
        raise RuntimeError(
            f"Cannot load official SpreadsheetBench 2 prompt: {config_path}: {exc}"
        ) from exc
    if not isinstance(template, str):
        raise RuntimeError(f"Official instance_template is not text: {config_path}")

    variables = {
        "{{spreadsheet_path}}": "input/input.xlsx",
        "{{output_path}}": "output/output.xlsx",
        # Insert the instruction last so marker-like text inside the public
        # instruction remains byte-for-byte unchanged.
        "{{instruction}}": case.instruction,
    }
    rendered = template
    for marker, value in variables.items():
        if marker not in rendered:
            raise RuntimeError(f"Official prompt is missing {marker}: {config_path}")
        rendered = rendered.replace(marker, value)
    return rendered


def official_model_call_limit(case: BenchmarkCase) -> int:
    """Read the released per-instance model-call limit for this task."""

    config_path, config = _official_agent_config(case)
    try:
        value = int(config["agent"]["model"]["per_instance_call_limit"])
    except (KeyError, TypeError, ValueError) as exc:
        raise RuntimeError(
            "Cannot load official SpreadsheetBench 2 per-instance call limit: "
            f"{config_path}: {exc}"
        ) from exc
    if value < 1:
        raise RuntimeError(
            "Official SpreadsheetBench 2 per-instance call limit must be positive: "
            f"{config_path}: {value}"
        )
    return value


def _official_agent_config(case: BenchmarkCase) -> tuple[Path, dict[str, Any]]:
    config_name = (
        "visualisation.yaml"
        if case.category == "Visualization"
        else "spreadsheet.yaml"
    )
    config_path = (
        case.category_root.parent.parent
        / "SWE-agent"
        / "config"
        / config_name
    )
    try:
        value = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise RuntimeError(
            f"Cannot load official SpreadsheetBench 2 config: {config_path}: {exc}"
        ) from exc
    if not isinstance(value, dict):
        raise RuntimeError(
            f"Official SpreadsheetBench 2 config is not a mapping: {config_path}"
        )
    return config_path, value
