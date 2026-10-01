"""Task-scoped MCP bridge for native Claude Code and Codex BIRD runs.

The bridge deliberately exposes only the official BIRD action contract.  It
does not receive the controlled solution SQL, test cases, or task annotations;
those remain in the evaluator services and scorer.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mcp.server.fastmcp import FastMCP

from .protocol import ACTION_COSTS, BirdAction
from .services import BirdServiceClient, BirdServiceUrls


def _agent_context_view(action_name: str, response: dict[str, Any]) -> dict[str, Any]:
    """Return a compact, retrievable view of bulk evidence for native CLIs.

    The durable event log intentionally retains the exact official response.
    Native CLI sessions, however, replay every MCP tool result on later turns.
    Returning bulk definitions and schema sample rows verbatim makes one early
    lookup dominate every later model request.  The compact view preserves DDL
    and catalog names, while the existing single-item tools and ``execute_sql``
    retain access to any omitted detail on demand.
    """
    if action_name == "get_schema":
        schema = str(response.get("schema") or "")
        compact = re.sub(
            r"\nFirst 3 rows:\n.*?(?=\n\n\nCREATE TABLE |\Z)",
            "\n-- Sample rows omitted from retained context; inspect values with execute_sql.\n",
            schema,
            flags=re.DOTALL,
        )
        return {"schema": compact} if compact != schema else response

    if action_name == "get_all_column_meanings":
        try:
            meanings = json.loads(str(response.get("column_meanings") or ""))
        except (TypeError, ValueError):
            return response
        if isinstance(meanings, dict) and meanings:
            return {
                "column_catalog": [str(name) for name in meanings if str(name).strip()],
                "context_note": (
                    "Bulk column meanings are retained in the audit log. Use "
                    "get_column_meaning for a catalog entry needed now."
                ),
            }
        return response

    if action_name == "get_all_knowledge_definitions":
        try:
            entries = json.loads(str(response.get("knowledge") or ""))
        except (TypeError, ValueError):
            return response
        if not isinstance(entries, list):
            return response
        names = [
            str(entry.get("knowledge") or entry.get("name") or "").strip()
            for entry in entries
            if isinstance(entry, dict)
        ]
        names = [name for name in names if name]
        if names:
            return {
                "knowledge_catalog": names,
                "context_note": (
                    "Bulk definitions are retained in the audit log. Use "
                    "get_knowledge_definition for a named definition needed now."
                ),
            }
    return response


@dataclass
class BirdNativeActionServer:
    """Enforce one phase's official action allowlist and budget locally."""

    task_id: str
    allowed_actions: set[str]
    client: BirdServiceClient
    event_log: Path
    budget_remaining: float | None = None
    reserved_submit_budget: float = 0.0
    clarification_remaining: int | None = None
    max_actions: int = 40
    max_submissions: int = 2
    actions_used: int = 0
    submissions_used: int = 0
    _terminal_reason: str | None = field(default=None, init=False)

    @classmethod
    def from_environment(cls) -> "BirdNativeActionServer":
        config_path = os.getenv("BIRD_MCP_CONFIG", "").strip()
        if not config_path:
            raise RuntimeError("BIRD_MCP_CONFIG is required for the BIRD MCP server.")
        payload = json.loads(Path(config_path).read_text(encoding="utf-8"))
        services = payload.get("services") or {}
        event_log = os.getenv("BIRD_MCP_EVENT_LOG") or payload.get("event_log")
        if not event_log:
            raise RuntimeError("BIRD MCP event log path is missing.")
        return cls(
            task_id=str(payload["task_id"]),
            allowed_actions={str(name) for name in payload.get("allowed_actions") or []},
            client=BirdServiceClient(
                BirdServiceUrls(
                    database=str(services.get("database") or "http://127.0.0.1:6002"),
                    user_simulator=str(services.get("user_simulator") or "http://127.0.0.1:6001"),
                )
            ),
            event_log=Path(str(event_log)),
            budget_remaining=_number_or_none(payload.get("budget_remaining")),
            reserved_submit_budget=float(payload.get("reserved_submit_budget") or 0.0),
            clarification_remaining=_int_or_none(payload.get("clarification_remaining")),
            max_actions=int(payload.get("max_actions") or 40),
            max_submissions=int(payload.get("max_submissions") or 2),
        )

    def dispatch(self, action: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        """Call exactly one official action and append a durable audit event."""
        arguments = dict(arguments or {})
        blocked = self._validate(action, arguments)
        if blocked:
            return {"ok": False, "error": blocked, "terminal_reason": self._terminal_reason}

        bird_action = BirdAction.from_mapping({"action": action, "arguments": arguments})
        try:
            response = self._dispatch(bird_action)
        except Exception as exc:  # Surface service failures to the CLI without inventing an action result.
            return {"ok": False, "error": f"official_service_error: {type(exc).__name__}: {exc}"}

        cost = float(ACTION_COSTS[action])
        self.actions_used += 1
        if action == "submit_sql":
            self.submissions_used += 1
        if action == "ask_user" and self.clarification_remaining is not None:
            self.clarification_remaining -= 1
        if self.budget_remaining is not None:
            self.budget_remaining -= cost
        self._write_event(
            {
                "action": action,
                "arguments": arguments,
                "response": response,
                "bird_coin_cost": cost,
                "metadata": {
                    "native_mcp": True,
                    "actions_used": self.actions_used,
                    "submissions_used": self.submissions_used,
                    "budget_remaining": self.budget_remaining,
                    "clarification_remaining": self.clarification_remaining,
                },
            }
        )
        # Persist the official response above, but avoid replaying bulk payloads
        # into every subsequent native CLI context window.
        result: dict[str, Any] = {"ok": True, "result": _agent_context_view(action, response)}
        if action == "submit_sql" and bool(response.get("passed")):
            self._terminal_reason = "submitted"
            self._write_event({"type": "terminal", "reason": self._terminal_reason})
            result["terminal_reason"] = self._terminal_reason
        return result

    def _validate(self, action: str, arguments: dict[str, Any]) -> str | None:
        if action not in ACTION_COSTS:
            return f"Unsupported BIRD action: {action!r}."
        if action not in self.allowed_actions:
            return f"Action {action!r} is not allowed in this BIRD phase."
        if self.actions_used >= self.max_actions:
            self._terminal_reason = "action_budget_exhausted"
            self._write_event({"type": "terminal", "reason": self._terminal_reason})
            return "Action budget is exhausted."
        if action == "submit_sql" and self.submissions_used >= self.max_submissions:
            self._terminal_reason = "submission_budget_exhausted"
            self._write_event({"type": "terminal", "reason": self._terminal_reason})
            return "Submission budget is exhausted."
        if action == "ask_user" and self.clarification_remaining is not None and self.clarification_remaining <= 0:
            self._terminal_reason = "clarification_budget_exhausted"
            self._write_event({"type": "terminal", "reason": self._terminal_reason})
            return "Clarification budget is exhausted."
        cost = float(ACTION_COSTS[action])
        if self.budget_remaining is not None and self.budget_remaining + 1e-9 < cost:
            self._terminal_reason = "budget_exhausted"
            self._write_event({"type": "terminal", "reason": self._terminal_reason})
            return "BIRD coin budget is exhausted."
        if (
            action != "submit_sql"
            and self.budget_remaining is not None
            and self.budget_remaining - cost + 1e-9 < self.reserved_submit_budget
        ):
            return "This action would consume coins reserved for required SQL submission."
        try:
            BirdAction.from_mapping({"action": action, "arguments": arguments})
        except ValueError as exc:
            return str(exc)
        return None

    def _dispatch(self, action: BirdAction) -> dict[str, Any]:
        args = action.arguments
        if action.name == "get_schema":
            return {"schema": self.client.schema(self.task_id)}
        if action.name == "get_all_column_meanings":
            return {"column_meanings": self.client.column_meanings(self.task_id)}
        if action.name == "get_column_meaning":
            return {
                "meaning": self.client.column_meaning(
                    self.task_id,
                    str(args.get("table_name") or ""),
                    str(args.get("column_name") or ""),
                )
            }
        if action.name == "get_all_external_knowledge_names":
            return {"names": self.client.knowledge_names(self.task_id)}
        if action.name == "get_knowledge_definition":
            return {
                "knowledge": self.client.knowledge(
                    self.task_id, str(args.get("knowledge_name") or "") or None
                )
            }
        if action.name == "get_all_knowledge_definitions":
            return {"knowledge": self.client.knowledge(self.task_id)}
        if action.name == "ask_user":
            return {"answer": self.client.ask_user(self.task_id, str(args.get("text") or ""))}
        if action.name == "execute_sql":
            return self.client.execute(self.task_id, str(args.get("sql") or args.get("text") or ""))
        return self.client.submit(self.task_id, str(args.get("sql") or args.get("text") or ""))

    def _write_event(self, row: dict[str, Any]) -> None:
        self.event_log.parent.mkdir(parents=True, exist_ok=True)
        with self.event_log.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
            handle.flush()
            os.fsync(handle.fileno())


def _number_or_none(value: Any) -> float | None:
    return float(value) if value is not None else None


def _int_or_none(value: Any) -> int | None:
    return int(value) if value is not None else None


def create_mcp_server(server: BirdNativeActionServer) -> FastMCP:
    """Create the stdio server with a fixed, public action schema."""
    mcp = FastMCP("bird", instructions="Use only the task-scoped official BIRD actions.")

    @mcp.tool(description="Return the isolated PostgreSQL schema.", structured_output=True)
    def get_schema() -> dict[str, Any]:
        return server.dispatch("get_schema")

    @mcp.tool(description="Return public column descriptions for the current task database.", structured_output=True)
    def get_all_column_meanings() -> dict[str, Any]:
        return server.dispatch("get_all_column_meanings")

    @mcp.tool(description="Return one column description.", structured_output=True)
    def get_column_meaning(table_name: str, column_name: str) -> dict[str, Any]:
        return server.dispatch("get_column_meaning", {"table_name": table_name, "column_name": column_name})

    @mcp.tool(description="List public external-knowledge entries.", structured_output=True)
    def get_all_external_knowledge_names() -> dict[str, Any]:
        return server.dispatch("get_all_external_knowledge_names")

    @mcp.tool(description="Read a named public external-knowledge entry.", structured_output=True)
    def get_knowledge_definition(knowledge_name: str) -> dict[str, Any]:
        return server.dispatch("get_knowledge_definition", {"knowledge_name": knowledge_name})

    @mcp.tool(description="Read all public external-knowledge entries.", structured_output=True)
    def get_all_knowledge_definitions() -> dict[str, Any]:
        return server.dispatch("get_all_knowledge_definitions")

    @mcp.tool(description="Ask the official user simulator one focused business clarification.", structured_output=True)
    def ask_user(text: str) -> dict[str, Any]:
        return server.dispatch("ask_user", {"text": text})

    @mcp.tool(description="Execute SQL in the isolated task database without scoring.", structured_output=True)
    def execute_sql(sql: str) -> dict[str, Any]:
        return server.dispatch("execute_sql", {"sql": sql})

    @mcp.tool(description="Submit final SQL to the official BIRD evaluator.", structured_output=True)
    def submit_sql(sql: str) -> dict[str, Any]:
        return server.dispatch("submit_sql", {"sql": sql})
    return mcp


def main() -> None:
    create_mcp_server(BirdNativeActionServer.from_environment()).run(transport="stdio")


if __name__ == "__main__":
    main()
