from __future__ import annotations

import hashlib
import json
import math
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol

import yaml


CATEGORIES = ("Debugging", "Financial_Model", "Template", "Visualization")
NON_VISUAL_CATEGORIES = ("Debugging", "Financial_Model", "Template")
BACKENDS = ("our", "claude_code", "codex")
PROMPT_CONTRACT_VERSION = "spreadsheetbench2.official-instance-template.v4"
PROMPT_TRANSPORT = "utf-8-lf"
DEFAULT_MODEL = "claude-sonnet-5"
SDK_VARIANTS = ("original", "production", "snapshot")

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

    @property
    def public_spreadsheet_path(self) -> Path:
        """Short workspace path that preserves the official input basename.

        The basename carries task semantics for SpreadsheetBench Debugging.
        Repeating the released dataset hierarchy inside an already isolated
        per-task workspace adds no information and can exceed Windows MAX_PATH.
        """

        return Path("input") / self.input_path.name

    @property
    def public_output_path(self) -> Path:
        """Short workspace output path that does not disclose a task ID."""

        return Path("output") / "output.xlsx"


@dataclass(frozen=True)
class PublicWorkspace:
    root: Path
    input_path: Path
    output_path: Path
    input_paths: tuple[Path, ...] = ()

    @property
    def generation_inputs(self) -> tuple[Path, ...]:
        return self.input_paths or (self.input_path,)


class PublicTaskCase(Protocol):
    """The generation-time task surface shared by benchmark adapters."""

    instruction: str

    @property
    def opaque_id(self) -> str: ...


@dataclass(frozen=True)
class AdapterRequest:
    case: PublicTaskCase
    workspace: PublicWorkspace
    tool_bin: Path | None
    prompt: str | None
    log_dir: Path
    model: str
    base_url: str
    api_key: str
    timeout_sec: int
    context_window: int
    model_call_limit: int = 50
    module_objective: str | None = None
    module_objective_contract: str = "public_dataset_instruction_only"
    prompt_contract: str = PROMPT_CONTRACT_VERSION
    provider_extra_body: dict[str, Any] = field(default_factory=dict)
    artifact_kind: Literal["workbook", "csv"] = "workbook"
    runtime_env: dict[str, str] = field(default_factory=dict)


@dataclass
class UsageMetrics:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    reported_cost_usd: float | None = None
    reported_credit_usage: float | None = None
    reported_credit_unit: str | None = None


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


def sdk_variant_contract(backend: str, variant: str) -> tuple[str, dict[str, str]]:
    if variant not in SDK_VARIANTS:
        raise ValueError(f"Unknown SDK variant: {variant}")
    if backend != "our":
        if variant != "original":
            raise ValueError("An optimized SDK variant applies only to backend=our")
        return "not_applicable", {}
    # Source selection, not removed feature flags, determines the implementation.
    return variant, {}


def workspace_runtime_policy(*, allow_paid: bool, ledger: Path | None,
                             cap: float | None, rates: list[float] | None,
                             precise_queries: bool = False,
                             protocol: str = 'anthropic_messages') -> dict[str, str]:
    """Explicit operator policy, forwarded unchanged to the workspace SDK."""
    if not allow_paid:
        raise ValueError('Our generation requires --allow-paid; no provider request started')
    if ledger is None or cap is None or not math.isfinite(cap) or cap <= 0:
        raise ValueError('Our generation requires --budget-ledger and positive --max-total-credits')
    if (rates is None or len(rates) != 4 or
            any(type(v) not in (float, int) or not math.isfinite(v) or v < 0 for v in rates)
            or max(rates) <= 0):
        raise ValueError('Specify four nonnegative --credit-rates in credits per million tokens')
    if protocol not in {'anthropic_messages', 'openai_chat', 'openai_responses'}:
        raise ValueError('Unsupported Our protocol')
    return {'DF_PROCESSING_ALLOW_PAID': '1',
            'DF_PROCESSING_BUDGET_LEDGER': str(ledger.expanduser().resolve()),
            'DF_PROCESSING_MAX_TOTAL_CREDITS': str(cap),
            'DF_PROCESSING_CREDIT_RATES': json.dumps(rates),
            'DF_PROCESSING_PRECISE_QUERIES': '1' if precise_queries else '0',
            'DF_PROCESSING_SWE_PROVIDER_PROTOCOL': protocol}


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
        "{{instruction}}": case.instruction,
        "{{spreadsheet_path}}": case.public_spreadsheet_path.as_posix(),
        "{{output_path}}": case.public_output_path.as_posix(),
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
