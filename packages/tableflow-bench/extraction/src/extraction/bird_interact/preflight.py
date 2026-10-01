"""Fail-fast checks for reproducible BIRD-INTERACT runs."""

from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from urllib.error import URLError
from urllib.request import Request, urlopen

from .adapters import _platform_command
from .models import BirdMode
from .sampling import load_tasks
from .services import BirdServiceClient, BirdServiceUrls


@dataclass
class PreflightReport:
    passed: bool
    checks: list[dict[str, str]] = field(default_factory=list)

    def add(self, name: str, status: str, detail: str) -> None:
        self.checks.append({"name": name, "status": status, "detail": detail})
        if status == "fail":
            self.passed = False

    def to_dict(self) -> dict[str, object]:
        return {"passed": self.passed, "checks": self.checks}


def _get_json(url: str, timeout: float = 5.0) -> dict[str, object]:
    request = Request(url, headers={"Accept": "application/json"})
    with urlopen(request, timeout=timeout) as response:  # nosec B310 - explicit local service endpoint
        return json.loads(response.read().decode("utf-8"))


def _simulator_probe_question(task: object) -> str | None:
    """Build a focused health probe without exposing evaluator-only data.

    The official user simulator quite reasonably rejects a generic request to
    "clarify something".  It can only answer a concrete business ambiguity.
    This helper uses a labeled ambiguity solely inside the preflight service
    probe; neither the term nor the response is included in agent context or
    persisted in the report.
    """
    raw = getattr(task, "raw", {})
    ambiguity = raw.get("user_query_ambiguity") if isinstance(raw, dict) else None
    if not isinstance(ambiguity, dict):
        return None
    for category in ("critical_ambiguity", "non_critical_ambiguity"):
        entries = ambiguity.get(category)
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            term = str(entry.get("term") or "").strip()
            if term:
                return f'In this task, could you clarify what "{term}" means in business terms?'
    return None


def run_preflight(
    *,
    data_path: str | Path,
    mode: BirdMode,
    backend: str = "our",
    require_ground_truth: bool = True,
    service_urls: dict[str, str] | None = None,
    model: str | None = None,
    expected_model: str = "claude-sonnet-5",
    verify_user_simulator: bool = True,
) -> PreflightReport:
    report = PreflightReport(passed=True)
    tasks = load_tasks(data_path)
    report.add("dataset", "pass", f"Loaded {len(tasks)} task(s) from {data_path}.")

    if require_ground_truth:
        missing = [task.instance_id for task in tasks if not task.raw.get("sol_sql")]
        report.add(
            "ground_truth",
            "fail" if missing else "pass",
            "Missing sol_sql for " + ", ".join(missing[:5]) if missing else "Ground-truth SQL is present locally.",
        )

    if mode == "c-interact" and not any(task.has_follow_up for task in tasks):
        report.add("follow_up", "fail", "c-Interact sample has no follow-up questions.")
    else:
        report.add("follow_up", "pass", "Follow-up fields are compatible with the selected mode.")

    for name, base_url in sorted((service_urls or {}).items()):
        try:
            health = _get_json(base_url.rstrip("/") + "/health")
            report.add(name, "pass", f"Healthy: {health}")
        except (URLError, TimeoutError, ValueError) as exc:
            report.add(name, "fail", f"Unavailable at {base_url}: {exc}")

    # HTTP health alone can pass while Lite schema files are not mounted and
    # every agent receives "Schema not available". Exercise the official
    # isolated lifecycle without invoking a model or scorer.
    urls = service_urls or {}
    db_url = urls.get("db_service")
    user_url = urls.get("user_service")
    if db_url and user_url and tasks:
        probe_task = next(
            (task for task in tasks if _simulator_probe_question(task)),
            tasks[0],
        )
        probe_id = "preflight_" + probe_task.instance_id
        client = BirdServiceClient(
            BirdServiceUrls(database=db_url, user_simulator=user_url)
        )
        try:
            client.initialize(
                task_id=probe_id,
                task_data=probe_task.raw,
                mode=mode,
            )
            schema = client.schema(probe_id)
            executed = client.execute(probe_id, "SELECT 1")
            schema_ready = bool(schema.strip()) and schema != "Schema not available"
            execute_ready = bool(executed.get("success"))
            report.add(
                "official_lifecycle",
                "pass" if schema_ready and execute_ready else "fail",
                "init/schema/execute/cleanup completed; "
                f"schema_chars={len(schema)}, execute_success={execute_ready}.",
            )
            if verify_user_simulator:
                # A green HTTP endpoint can still hide a broken simulator LLM
                # configuration. Ask one focused business question before
                # spending any evaluated-backend model budget. A generic
                # request is intentionally unanswerable to the official
                # simulator and caused false preflight failures.
                question = _simulator_probe_question(probe_task)
                try:
                    # Keep a stuck simulator from delaying an entire batch
                    # before any evaluated-agent call has begun. This is a
                    # diagnostic bound, not a task-time limit.
                    clarification = client.ask_user(probe_id, question, timeout=30.0).strip() if question else ""
                    fallback = clarification.lower() == "i'm not sure i understand your question."
                    report.add(
                        "official_user_simulator",
                        "fail" if not clarification or fallback else "pass",
                        "Clarification probe returned "
                        + ("the simulator fallback response." if fallback else f"{len(clarification)} character(s)."),
                    )
                except Exception as exc:
                    # The simulator is an official external service. Its
                    # transient timeout must not be misclassified as a broken
                    # database lifecycle or a failed evaluated-agent call.
                    # The runner still records any task-time recurrence as an
                    # infra failure and retries it under the normal policy.
                    report.add(
                        "official_user_simulator",
                        "warn",
                        f"Focused clarification probe timed out or failed: {type(exc).__name__}: {exc}",
                    )
        except Exception as exc:
            report.add(
                "official_lifecycle",
                "fail",
                f"Task lifecycle probe failed: {type(exc).__name__}: {exc}",
            )
        finally:
            try:
                client.cleanup(probe_id)
            except Exception as exc:
                report.add(
                    "official_lifecycle_cleanup",
                    "fail",
                    f"Task lifecycle cleanup failed: {type(exc).__name__}: {exc}",
                )

    if model:
        report.add(
            "model",
            "pass" if model == expected_model else "fail",
            f"Configured model={model!r}; expected={expected_model!r}.",
        )

    if backend == "our":
        try:
            from tableflow.extraction.agents.interactive_sql_agent import InteractiveSQLAgent

            if not InteractiveSQLAgent:
                raise ImportError("InteractiveSQLAgent is unavailable")
            report.add(
                "tableflow_action_bridge",
                "pass",
                "Resumable interactive Extraction session is importable.",
            )
        except ImportError as exc:
            report.add("tableflow_action_bridge", "fail", str(exc))
    else:
        executable = "claude" if backend == "claude-code" else "codex"
        resolved = shutil.which(executable)
        if not resolved:
            report.add("headless_cli", "fail", f"{executable!r} is not on PATH.")
        else:
            try:
                completed = subprocess.run(
                    _platform_command([resolved, "--version"]),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=20,
                    check=False,
                )
                version = (completed.stdout or completed.stderr or "").strip()
                report.add(
                    "headless_cli",
                    "pass" if completed.returncode == 0 else "fail",
                    f"{resolved}: {version or 'version command failed'}",
                )
            except (OSError, subprocess.SubprocessError) as exc:
                report.add("headless_cli", "fail", f"Cannot execute {resolved}: {exc}")
    return report


def write_preflight(report: PreflightReport, output_path: str | Path) -> None:
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report.to_dict(), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
