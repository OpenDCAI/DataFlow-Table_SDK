from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from processing_sdk_cc.internal.bench.run_online_lesson_ablation import probe_provider_ready
from processing_sdk_cc.internal.bench.run_reproducible_checkpoint import environment_metadata, git_metadata
from processing_sdk_cc.internal.config import (
    ProcessingClaudeSDKConfig,
    api_key_source_diagnostics,
    resolve_api_key_source,
    resolve_base_url_source,
)


ROOT = Path(__file__).resolve().parents[3]


def utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _sanitize_probe(probe: dict[str, Any]) -> dict[str, Any]:
    sanitized = dict(probe)
    for key in ("api_key", "x-api-key", "authorization"):
        sanitized.pop(key, None)
    return sanitized


def check_provider_ready(
    *,
    model: str = "",
    base_url: str = "",
    api_key: str = "",
    timeout_sec: int = 30,
    call_provider: bool = True,
) -> dict[str, Any]:
    config = ProcessingClaudeSDKConfig()
    resolved_model = model or config.model_name
    resolved_base_url = base_url or config.base_url or "http://127.0.0.1:18080"
    resolved_api_key = api_key or config.api_key
    key_diagnostics = (
        [{"source": "argument", "kind": "argument", "status": "present"}]
        if api_key
        else api_key_source_diagnostics()
    )
    if not call_provider:
        probe = {
            "schema_version": "dataflow.sdk_provider_preflight.v1",
            "ready": None,
            "skipped": True,
            "reason": "provider_call_disabled",
            "base_url": resolved_base_url,
            "model": resolved_model,
        }
    else:
        probe = run_provider_ready_probe_with_hard_timeout(
            base_url=resolved_base_url,
            api_key=resolved_api_key,
            model=resolved_model,
            timeout_sec=max(1, int(timeout_sec)),
        )
    probe = _sanitize_probe(probe)
    key_guidance = provider_key_setup_guidance(key_diagnostics)
    summary = provider_readiness_summary(
        api_key_present=bool(resolved_api_key),
        call_provider=call_provider,
        probe=probe,
        key_guidance=key_guidance,
    )
    return {
        "schema_version": "dataflow.sdk_provider_ready_check.v1",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "model": resolved_model,
        "base_url": resolved_base_url,
        "api_key_present": bool(resolved_api_key),
        "api_key_source": "argument" if api_key else resolve_api_key_source(),
        "api_key_source_diagnostics": key_diagnostics,
        "key_setup_guidance": key_guidance,
        "base_url_source": "argument" if base_url else resolve_base_url_source(),
        "provider_call_enabled": call_provider,
        "timeout_sec": max(1, int(timeout_sec)),
        "probe_hard_timeout_sec": _probe_hard_timeout_sec(timeout_sec),
        "probe": probe,
        "ready": probe.get("ready"),
        "status": probe.get("status") or probe.get("reason") or "",
        "http_status": probe.get("http_status"),
        "failure_type": probe.get("failure_type") or "",
        "retryable": bool(probe.get("retryable")) if probe.get("retryable") is not None else False,
        "operator_action": probe.get("operator_action") or "",
        "readiness_summary": summary,
        "provider_log_diagnostic": probe.get("provider_log_diagnostic"),
        "git": git_metadata(),
        "environment": environment_metadata(),
        "claim_limits": [
            "This check only verifies provider reachability and local configuration.",
            "It does not run benchmark tasks and does not prove Agent accuracy.",
            "API keys are not written to the report.",
        ],
    }


def run_provider_ready_probe_with_hard_timeout(
    *,
    base_url: str,
    api_key: str,
    model: str,
    timeout_sec: int,
) -> dict[str, Any]:
    """Run the live provider preflight in a killable child process.

    Some upstream/proxy failures can hang below urllib's request timeout. The
    worker UI must never block indefinitely just because provider readiness is
    unavailable, so the parent process enforces a hard subprocess timeout and
    returns a structured provider failure instead.
    """
    if not base_url or not api_key:
        return probe_provider_ready(
            base_url=base_url,
            api_key=api_key,
            model=model,
            timeout_sec=max(1, int(timeout_sec)),
        )
    env = os.environ.copy()
    env["DF_LAB_API_KEY"] = api_key
    env["DF_PROCESSING_SDK_MODEL"] = model
    env["DF_PROCESSING_SDK_BASE_URL"] = base_url
    command = [
        sys.executable,
        "-m",
        "processing_sdk_cc.internal.bench.provider_probe_child",
        "--model",
        model,
        "--base-url",
        base_url,
        "--timeout-sec",
        str(max(1, int(timeout_sec))),
    ]
    hard_timeout = _probe_hard_timeout_sec(timeout_sec)
    started = datetime.now(timezone.utc)
    try:
        completed = subprocess.run(
            command,
            env=env,
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=hard_timeout,
        )
    except subprocess.TimeoutExpired:
        return {
            "schema_version": "dataflow.sdk_provider_preflight.v1",
            "ready": False,
            "skipped": False,
            "status": "provider_probe_timeout",
            "failure_type": "provider_probe_timeout",
            "retryable": True,
            "operator_action": "increase_provider_timeout_or_check_proxy_streaming_hang",
            "base_url": base_url,
            "model": model,
            "elapsed_sec": (datetime.now(timezone.utc) - started).total_seconds(),
            "hard_timeout_sec": hard_timeout,
        }
    stdout = (completed.stdout or "").strip()
    stderr_tail = (completed.stderr or "")[-1000:]
    if completed.returncode != 0:
        return {
            "schema_version": "dataflow.sdk_provider_preflight.v1",
            "ready": False,
            "skipped": False,
            "status": "provider_probe_child_error",
            "failure_type": "provider_probe_child_error",
            "retryable": True,
            "operator_action": "inspect_provider_probe_child_stderr",
            "base_url": base_url,
            "model": model,
            "elapsed_sec": (datetime.now(timezone.utc) - started).total_seconds(),
            "child_returncode": completed.returncode,
            "stderr_tail": stderr_tail,
        }
    try:
        probe = json.loads(stdout.splitlines()[-1])
    except (json.JSONDecodeError, IndexError):
        return {
            "schema_version": "dataflow.sdk_provider_preflight.v1",
            "ready": False,
            "skipped": False,
            "status": "provider_probe_child_bad_json",
            "failure_type": "provider_probe_child_bad_json",
            "retryable": True,
            "operator_action": "inspect_provider_probe_child_stdout",
            "base_url": base_url,
            "model": model,
            "elapsed_sec": (datetime.now(timezone.utc) - started).total_seconds(),
            "stdout_tail": stdout[-1000:],
            "stderr_tail": stderr_tail,
        }
    probe.setdefault("elapsed_sec", (datetime.now(timezone.utc) - started).total_seconds())
    probe["probe_child_process"] = True
    probe["hard_timeout_sec"] = hard_timeout
    return probe


def _probe_hard_timeout_sec(timeout_sec: int) -> int:
    return max(5, int(timeout_sec) + min(15, max(5, int(timeout_sec) // 2)))


def provider_key_setup_guidance(diagnostics: list[dict[str, Any]]) -> dict[str, Any]:
    usable = [
        item
        for item in diagnostics
        if str(item.get("status") or "").startswith("usable") or item.get("status") == "present"
    ]
    configured_file = next((item for item in diagnostics if item.get("source") == "DF_API_KEY_FILE"), {})
    codex = next((item for item in diagnostics if item.get("source") == "DF_PROCESSING_SDK_USE_CODEX_AUTH"), {})
    actions: list[str] = []
    if not usable:
        actions.extend(
            [
                "Set DF_LAB_API_KEY or DF_API_KEY in the worker shell before bounded Opus validation.",
                "Or set DF_API_KEY_FILE to a plain-text key file or JSON file with api_key/DF_API_KEY/OPENAI_API_KEY.",
                "Use DF_PROCESSING_SDK_USE_CODEX_AUTH=1 only when local Codex auth is intentionally allowed.",
            ]
        )
    elif configured_file.get("status") in {"missing", "empty", "invalid_json", "no_supported_api_key_field"}:
        actions.append("DF_API_KEY_FILE is configured but not usable; inspect file path/format without printing the key.")
    return {
        "ready": bool(usable),
        "usable_sources": [str(item.get("source")) for item in usable],
        "accepted_sources": [
            "DF_LAB_API_KEY",
            "DF_API_KEY",
            "ANTHROPIC_API_KEY",
            "ANTHROPIC_AUTH_TOKEN",
            "OPENAI_API_KEY",
            "DF_API_KEY_FILE",
            "DF_PROCESSING_SDK_USE_CODEX_AUTH=1",
        ],
        "df_api_key_file_status": configured_file.get("status") or "not_configured",
        "codex_auth_status": codex.get("status") or ("enabled" if codex.get("enabled") else "disabled"),
        "recommended_actions": actions,
    }


def provider_readiness_summary(
    *,
    api_key_present: bool,
    call_provider: bool,
    probe: dict[str, Any],
    key_guidance: dict[str, Any],
) -> dict[str, Any]:
    if not api_key_present:
        return {
            "state": "missing_key_source",
            "message": "Provider service may be reachable, but this shell has no supported API key source.",
            "next_action": "configure_provider_key_source",
            "blocking": True,
            "recommended_actions": key_guidance.get("recommended_actions") or [],
        }
    if not call_provider:
        return {
            "state": "config_ready_call_disabled",
            "message": "A key source is configured, but the live provider call was disabled.",
            "next_action": "run_provider_ready_with_call",
            "blocking": False,
            "recommended_actions": ["Run provider-ready with call_provider=true before expensive validation batches."],
        }
    if probe.get("ready") is True:
        return {
            "state": "ready",
            "message": "Provider preflight succeeded for the requested model.",
            "next_action": "run_bounded_validation",
            "blocking": False,
            "recommended_actions": [],
        }
    failure_type = str(probe.get("failure_type") or "")
    if failure_type in {"auth_failed", "auth_token_revoked", "api_key_not_set"} or probe.get("http_status") == 401:
        return {
            "state": "auth_or_account_blocked",
            "message": "A key source exists, but the provider rejected authentication or the upstream account is blocked.",
            "next_action": probe.get("operator_action") or "check_api_key_or_upstream_account_auth",
            "blocking": True,
            "recommended_actions": [probe.get("operator_action") or "check_api_key_or_upstream_account_auth"],
        }
    return {
        "state": "provider_not_ready",
        "message": "Provider preflight did not succeed; inspect failure_type/http_status before changing lessons.",
        "next_action": probe.get("operator_action") or "inspect_provider_failure",
        "blocking": True,
        "recommended_actions": [probe.get("operator_action") or "inspect_provider_failure"],
    }


def write_markdown(path: Path, report: dict[str, Any]) -> None:
    summary = report.get("readiness_summary") or {}
    key_guidance = report.get("key_setup_guidance") or {}
    lines = [
        "# Provider Ready Check",
        "",
        f"- model: `{report['model']}`",
        f"- base_url: `{report['base_url']}`",
        f"- api_key_present: `{report['api_key_present']}`",
        f"- api_key_source: `{report['api_key_source']}`",
        f"- provider_call_enabled: `{report['provider_call_enabled']}`",
        f"- ready: `{report['ready']}`",
        f"- status: `{report['status']}`",
        f"- http_status: `{report.get('http_status')}`",
        f"- failure_type: `{report.get('failure_type')}`",
        f"- retryable: `{report.get('retryable')}`",
        f"- operator_action: `{report.get('operator_action')}`",
        f"- readiness_state: `{summary.get('state')}`",
        f"- next_action: `{summary.get('next_action')}`",
        f"- blocking: `{summary.get('blocking')}`",
        "",
        "## Readiness Summary",
        "",
        f"- {summary.get('message') or ''}",
        "",
        "## Key Setup Guidance",
        "",
        f"- key_setup_ready: `{key_guidance.get('ready')}`",
        f"- usable_sources: `{', '.join(key_guidance.get('usable_sources') or [])}`",
        f"- accepted_sources: `{', '.join(key_guidance.get('accepted_sources') or [])}`",
        *[f"- {item}" for item in key_guidance.get("recommended_actions") or []],
        "",
        "## Key Source Diagnostics",
        "",
    ]
    for item in report.get("api_key_source_diagnostics", []):
        details = []
        if "enabled" in item:
            details.append(f"enabled={item.get('enabled')}")
        if "path_configured" in item:
            details.append(f"path_configured={item.get('path_configured')}")
        lines.append(
            f"- `{item.get('source')}` ({item.get('kind')}): `{item.get('status')}`"
            + (f" ({', '.join(details)})" if details else "")
        )
    lines.extend(
        [
            "",
        "## Probe",
        "",
        "```json",
        json.dumps(report.get("probe") or {}, ensure_ascii=False, indent=2),
        "```",
        "",
        "## Claim Limits",
        "",
        ]
    )
    lines.extend(f"- {item}" for item in report.get("claim_limits", []))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Check Anthropic-compatible provider readiness before online batches.")
    parser.add_argument("--model", default="")
    parser.add_argument("--base-url", default="")
    parser.add_argument("--api-key", default="")
    parser.add_argument("--timeout-sec", type=int, default=30)
    parser.add_argument("--output-dir", default=str(ROOT / "runs" / f"provider_ready_check_{utc_stamp()}"))
    parser.add_argument("--no-call", action="store_true", help="Only inspect local config; do not call /v1/messages.")
    parser.add_argument("--allow-not-ready", action="store_true", help="Return exit code 0 even when the provider is not ready.")
    return parser


def main() -> None:
    args = build_parser().parse_args()
    output_dir = Path(args.output_dir)
    report = check_provider_ready(
        model=args.model,
        base_url=args.base_url,
        api_key=args.api_key,
        timeout_sec=max(1, int(args.timeout_sec)),
        call_provider=not bool(args.no_call),
    )
    output_dir.mkdir(parents=True, exist_ok=True)
    _write_json(output_dir / "provider_ready_check.json", report)
    write_markdown(output_dir / "provider_ready_check.md", report)
    print(
        json.dumps(
            {
                "ready": report["ready"],
                "status": report["status"],
                "readiness_state": (report.get("readiness_summary") or {}).get("state"),
                "next_action": (report.get("readiness_summary") or {}).get("next_action"),
                "model": report["model"],
                "base_url": report["base_url"],
                "api_key_present": report["api_key_present"],
                "provider_call_enabled": report["provider_call_enabled"],
                "output_dir": str(output_dir),
            },
            ensure_ascii=False,
        )
    )
    if not args.allow_not_ready and report["provider_call_enabled"] and report["ready"] is not True:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
