"""Shared execution facts and runtime dispatch decisions.

This module deliberately knows nothing about benchmarks or scoring.  Producers
record only evidence they can prove; the processing runtime owns the single
mapping from those facts to control-flow decisions.
"""

from __future__ import annotations

from typing import Any, Literal


EVENT_SCHEMA = "tableflow.processing.execution-event.v2"
DispatchDecision = Literal[
    "complete",
    "feedback_to_model",
    "recover_locally",
    "fail_harness",
    "pause_external",
    "pause_diagnosis",
]


def make_execution_event(
    *,
    stage: str,
    code: str,
    state: str,
    origin: str = "unknown",
    model_actionable: bool | None = None,
    termination_kind: str = "error",
    cause_evidence: dict[str, Any] | None = None,
    effects: dict[str, str] | None = None,
    recovery_action: str = "none",
    safe_to_retry: bool | None = None,
    **facts: Any,
) -> dict[str, Any]:
    event = {
        "schema_version": EVENT_SCHEMA,
        "stage": str(stage),
        "code": str(code),
        "state": str(state),
        "origin": str(origin),
        "model_actionable": model_actionable,
        "termination_kind": str(termination_kind),
        "cause_evidence": dict(cause_evidence or {}),
        "effects": {
            "request": "unknown",
            "session": "unknown",
            "script": "unknown",
            **dict(effects or {}),
        },
        "recovery_action": str(recovery_action),
        # Causality and retry safety are deliberately separate axes.  A
        # program error may be actionable after cleanup, while an Excel/IPC
        # interruption may be retryable without asking the model to rewrite.
        "safe_to_retry": safe_to_retry,
        **facts,
    }
    return event


def normalize_execution_event(value: Any) -> dict[str, Any]:
    """Read v2 or historical events without inventing responsibility."""

    source = value if isinstance(value, dict) else {}
    if source.get("schema_version") == EVENT_SCHEMA:
        errors = []
        for key in ("stage", "code", "state", "origin", "recovery_action"):
            if not isinstance(source.get(key), str) or not source[key]:
                errors.append(key)
        if not isinstance(source.get("state"), str) or source["state"] not in {"completed", "failed", "interrupted", "running", "ready"}:
            errors.append("state")
        if not isinstance(source.get("origin"), str) or source["origin"] not in {"none", "unknown", "model_program", "harness", "provider", "external_infrastructure"}:
            errors.append("origin")
        if "model_actionable" not in source or (source["model_actionable"] is not None and type(source["model_actionable"]) is not bool):
            errors.append("model_actionable")
        if "safe_to_retry" in source and (
            source["safe_to_retry"] is not None
            and type(source["safe_to_retry"]) is not bool
        ):
            errors.append("safe_to_retry")
        effects = source.get("effects")
        known_effects = {"none", "unknown", "partial", "private_partial", "not_started",
                         "started_unknown", "durable_candidate", "private_open_workbook",
                         "private_modified_workbook", "private_saved_workbook"}
        if not isinstance(effects, dict) or not all(
            isinstance(effects.get(k), str) and effects[k] in known_effects
            for k in ("request", "session", "script")
        ):
            errors.append("effects")
        recovery = source.get("recovery_action")
        if not isinstance(recovery, str) or recovery not in {
            "none", "wait_operator", "retry_admission", "resume_observation",
            "resume_publication", "retry_same_request",
        }:
            errors.append("recovery_action")
        evidence = source.get("cause_evidence") or {}
        if not isinstance(evidence, dict):
            errors.append("cause_evidence")
        elif source.get("state") == "completed" and (
            evidence.get("returncode", 0) != 0
            or source.get("returncode", 0) != 0
            or source.get("termination_kind") in {"interruption", "resource_limit"}
        ):
            errors.append("conflicting_completion")
        if errors:
            return make_execution_event(
                stage="event_validation", code="invalid_execution_event", state="failed",
                origin="harness", model_actionable=False,
                cause_evidence={"invalid_fields": sorted(set(errors)), "original_event": dict(source)},
            )
        return dict(source)
    legacy_effect = str(source.get("side_effects") or "unknown")
    script_effect = {
        "none": "not_started" if source.get("stage") in {"admission_wait", "service_starting"} else "unknown",
        "private_partial": "started_unknown",
        "durable_candidate": "durable_candidate",
    }.get(legacy_effect, "unknown")
    return make_execution_event(
        stage=str(source.get("stage") or "unknown"),
        code=str(source.get("code") or "unknown"),
        state=str(source.get("state") or "interrupted"),
        origin=str(source.get("origin") or "unknown"),
        model_actionable=(source.get("model_actionable") if isinstance(source.get("model_actionable"), bool) else None),
        termination_kind=str(source.get("termination_kind") or ("none" if source.get("state") == "completed" else "interruption")),
        cause_evidence=(source.get("cause_evidence") if isinstance(source.get("cause_evidence"), dict) else {}),
        effects={"request": legacy_effect, "session": "unknown", "script": script_effect},
        recovery_action=str(source.get("recovery_action") or source.get("recovery") or "none"),
        safe_to_retry=(
            source.get("safe_to_retry")
            if isinstance(source.get("safe_to_retry"), bool)
            else None
        ),
    )


def merge_execution_events(
    program_event: Any,
    service_event: Any = None,
    *,
    cleanup_event: Any = None,
) -> dict[str, Any]:
    """Merge process, workbook-service and cleanup facts without losing cause.

    The old runner treated a later service/close failure as the whole result.
    This function keeps the first *causal* program failure when it is
    explicitly actionable, and records lifecycle failures as related facts.
    A service failure is allowed to become primary only when its evidence
    explicitly says it caused the program exit (or the program never started).
    It never infers a Python exception from a bare non-zero return code.
    """

    program = normalize_execution_event(program_event)
    if not isinstance(service_event, dict) or not service_event:
        if cleanup_event:
            program.setdefault("related_events", []).append(
                normalize_execution_event(cleanup_event)
            )
        return program

    service = normalize_execution_event(service_event)
    program_effect = str((program.get("effects") or {}).get("script") or "unknown")
    service_evidence = service.get("cause_evidence") or {}
    explicitly_caused = bool(
        service_evidence.get("caused_program_exit")
        or service.get("causal_relation") == "caused_program_exit"
    )
    script_not_started = program_effect == "not_started"
    program_actionable = (
        program.get("origin") == "model_program"
        and program.get("model_actionable") is True
        and program.get("state") in {"failed", "interrupted"}
    )

    if explicitly_caused or (script_not_started and service.get("state") in {"failed", "interrupted"}):
        primary = dict(service)
        related = [program]
    elif program_actionable:
        # A generated-script error remains the model-facing cause even when
        # closing Excel subsequently reports COMError.  The latter is useful
        # for cleanup/retry policy but cannot erase the actionable traceback.
        primary = dict(program)
        related = [service]
    else:
        # For successful programs, an unsuccessful publication/close is an
        # external lifecycle result.  Keep it primary so no artifact is
        # silently reported as delivered.  A healthy service record adds no
        # control-flow event and is retained by the caller as metadata.
        if service.get("state") in {"failed", "interrupted"}:
            primary = dict(service)
            related = [program]
        else:
            primary = dict(program)
            related = []

    if cleanup_event:
        related.append(normalize_execution_event(cleanup_event))
    if related:
        primary["related_events"] = related
    primary["cause_evidence"] = {
        **dict(primary.get("cause_evidence") or {}),
        "program_event_preserved": True,
        "service_event_present": True,
    }
    # Retry safety is an ownership fact, never a consequence of origin,
    # actionability, return code or event ordering.  Callers must attach an
    # explicit owner_cleanup result after all process/Workbook cleanup; keep
    # ``None`` when that proof is absent.
    return primary


def dispatch_execution_event(value: Any) -> DispatchDecision:
    event = normalize_execution_event(value)
    if event["state"] == "completed":
        return "complete"
    origin = event["origin"]
    actionable = event["model_actionable"]
    recovery = event["recovery_action"]
    script_effect = str((event.get("effects") or {}).get("script") or "unknown")
    if origin == "harness":
        return "fail_harness"
    if actionable is True:
        return "feedback_to_model"
    if (
        recovery == "retry_admission"
        and event["stage"] in {"admission_wait", "service_starting"}
        and script_effect == "not_started"
        and event.get("safe_to_retry") is True
    ) or (
        recovery in {"resume_observation", "resume_publication"}
        and script_effect == "durable_candidate"
        and event.get("safe_to_retry") is True
    ):
        return "recover_locally"
    if origin in {"external_infrastructure", "provider"}:
        return "pause_external"
    # A late wrapper (for example an Excel close/IPC envelope) may have become
    # the primary event while the generated process failure was retained as a
    # related fact.  Consult only explicitly actionable related events; never
    # infer actionability from a non-zero exit, a retry flag, or an arbitrary
    # text message.  External/provider events remain authoritative above so a
    # transport outage cannot be turned into a code-repair prompt merely
    # because an older related event happened to be actionable.
    if _related_model_actionable(event):
        return "feedback_to_model"
    return "pause_diagnosis"


def _related_model_actionable(event: dict[str, Any], *, _depth: int = 0) -> bool:
    """Return whether a bounded related-event chain proves model actionability."""

    if _depth >= 3 or not isinstance(event, dict):
        return False
    for raw in event.get("related_events") or ():
        related = normalize_execution_event(raw)
        if (
            related.get("origin") == "model_program"
            and related.get("model_actionable") is True
            and related.get("state") in {"failed", "interrupted"}
        ):
            return True
        if _related_model_actionable(related, _depth=_depth + 1):
            return True
    return False
