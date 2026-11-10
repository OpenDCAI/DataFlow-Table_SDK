import asyncio
import json
import os
import unittest
from unittest.mock import Mock, patch

from tableflow_bench.extraction.bird_interact.metrics import summarize
from tableflow_bench.extraction.bird_interact.replicates import summarize_replicates
from tableflow_bench.extraction.bird_interact.models import BirdRunRecord, RunPricing
from tableflow_bench.extraction.bird_interact.adapters import (
    ClaudeCodeAdapter,
    CodexAdapter,
    HeadlessCLIAdapter,
    _codex_bridge_base,
    _codex_runtime_home,
    _disable_reasoning_for_model,
    _headless_cli_timeout_seconds,
    _our_timeout_seconds,
    _headless_prompt,
    _interactive_turn_from_state,
    _native_prompt,
    _read_mcp_events,
    _normalize_usage,
    _parse_cli_output,
    _platform_command,
)
from tableflow_bench.extraction.bird_interact.claude_messages_bridge import (
    _has_terminal_submission,
    _message_events,
    chat_to_messages,
    messages_to_chat,
)
from tableflow_bench.extraction.bird_interact.codex_responses_bridge import (
    _chat_payload_from_sse,
    _codex_model_entry,
    _empty_response_retry_request,
    _response_events,
    _response_shape,
    chat_to_response,
    responses_to_chat,
)
from tableflow.extraction.agents.interactive_sql_agent import (
    ExternalFeedbackRepairPolicy,
    InteractiveSQLAgent,
    InteractiveExtractionTurn,
    SemanticContractPolicy,
    _Session,
)
from tableflow_bench.extraction.bird_interact.preflight import run_preflight
from tableflow_bench.extraction.bird_interact.protocol import (
    BirdAction,
    BirdActionProtocolError,
    BirdTurnState,
    NativePhaseResult,
    undefined_business_terms,
)
from tableflow_bench.extraction.bird_interact.runner import BirdRunner, _context_safe_tool_response
from tableflow_bench.extraction.bird_interact.native_mcp import BirdNativeActionServer, _agent_context_view
from tableflow_bench.extraction.bird_interact.sampling import (
    create_oneshot_readonly_manifest,
    create_sample_manifest,
    is_read_only_request,
    load_tasks,
    select_tasks,
)


def _task(index: int, database: str, follow_up: bool) -> dict:
    return {
        "instance_id": f"task-{index}",
        "selected_database": database,
        "amb_user_query": f"question {index}",
        "follow_up": {"query": "then what?"} if follow_up else {},
    }


def _mock_model_replies(agent, replies):
    agent.api_base, agent.api_key, agent.model = 'http://offline.invalid/v1', 'dummy', 'generic'
    agent.timeout_seconds = 1
    responses = []
    for payload, usage in replies:
        response = Mock(status_code=200, text='')
        response.json.return_value = {
            'choices': [{'message': {'content': json.dumps(payload)}, 'finish_reason': 'stop'}],
            'usage': {'prompt_tokens': usage['input_tokens'], 'completion_tokens': usage['output_tokens']},
        }
        responses.append(response)
    return patch('tableflow.extraction.agents.interactive_sql_agent.requests.post', side_effect=responses)


class BirdInteractTests(unittest.TestCase):
    def test_codex_runtime_home_uses_a_configurable_persistent_cache(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as directory:
            expected = Path(directory) / "runtime-home"
            with patch.dict("os.environ", {"BIRD_CODEX_RUNTIME_HOME": str(expected)}, clear=True):
                actual = _codex_runtime_home()
                self.assertEqual(actual, expected)
                self.assertTrue(actual.exists())

    def test_codex_native_mcp_approves_only_the_task_scoped_bird_server(self):
        from pathlib import Path
        from tableflow_bench.extraction.bird_interact.adapters import _codex_config

        config = _codex_config(
            "http://127.0.0.1:4019/v1",
            Path("C:/temp/bird-mcp.json"),
            Path("C:/temp/events.jsonl"),
            Path("C:/temp/bird-workspace"),
        )
        self.assertIn("[mcp_servers.bird]", config)
        self.assertIn('default_tools_approval_mode = "approve"', config)

    def test_headless_cli_timeout_is_long_enough_and_configurable(self):
        with patch.dict("os.environ", {}, clear=True):
            self.assertEqual(_headless_cli_timeout_seconds(), 600.0)
        with patch.dict("os.environ", {"BIRD_HEADLESS_TIMEOUT_SECONDS": "720"}):
            self.assertEqual(_headless_cli_timeout_seconds(), 720.0)
        with patch.dict("os.environ", {"BIRD_HEADLESS_TIMEOUT_SECONDS": "invalid"}):
            self.assertEqual(_headless_cli_timeout_seconds(), 600.0)

    def test_our_timeout_matches_headless_budget_and_is_configurable(self):
        with patch.dict("os.environ", {}, clear=True):
            self.assertEqual(_our_timeout_seconds(), 600.0)
        with patch.dict(
            "os.environ",
            {"BIRD_HEADLESS_TIMEOUT_SECONDS": "720"},
            clear=True,
        ):
            self.assertEqual(_our_timeout_seconds(), 720.0)
        with patch.dict(
            "os.environ",
            {"BIRD_HEADLESS_TIMEOUT_SECONDS": "720", "BIRD_OUR_TIMEOUT_SECONDS": "900"},
            clear=True,
        ):
            self.assertEqual(_our_timeout_seconds(), 900.0)
        with patch.dict(
            "os.environ",
            {"BIRD_OUR_TIMEOUT_SECONDS": "invalid"},
            clear=True,
        ):
            self.assertEqual(_our_timeout_seconds(), 600.0)

    def test_reasoning_disable_can_target_configured_models(self):
        with patch.dict("os.environ", {"BIRD_DISABLE_REASONING_MODELS": "deepseek-v4-flash, other-model"}, clear=True):
            self.assertTrue(_disable_reasoning_for_model("deepseek-v4-flash"))
            self.assertFalse(_disable_reasoning_for_model("claude-sonnet-5"))
        with patch.dict("os.environ", {"BIRD_DISABLE_MODEL_REASONING": "true"}, clear=True):
            self.assertTrue(_disable_reasoning_for_model("any-model"))

    def test_action_parser_keeps_first_json_object_when_model_adds_prose(self):
        payload = InteractiveSQLAgent._json_object(
            "I will use the permitted action.\n"
            "```json\n"
            '{"action":"get_schema","arguments":{}}\n'
            "```\n"
            'Diagnostic note: {"example_only":true}'
        )
        self.assertEqual(payload, {"action": "get_schema", "arguments": {}})

    def test_sampling_is_deterministic_and_data_free(self):
        from tempfile import TemporaryDirectory
        from pathlib import Path

        with TemporaryDirectory() as directory:
            data = Path(directory) / "bird.jsonl"
            data.write_text(
                "\n".join(json.dumps(_task(i, f"db-{i % 2}", bool(i % 2))) for i in range(8)) + "\n",
                encoding="utf-8",
            )
            tasks = load_tasks(data)
            first = select_tasks(tasks, count=4, seed=7)
            second = select_tasks(tasks, count=4, seed=7)
            self.assertEqual(
                [task.instance_id for task in first],
                [task.instance_id for task in second],
            )

            manifest = create_sample_manifest(data, mode="a-interact", count=4, seed=7)
            self.assertEqual(manifest.task_ids, [task.instance_id for task in first])
            self.assertNotIn("sol_sql", json.dumps(manifest.to_dict()))

    def test_oneshot_manifest_uses_public_read_only_requests_only(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as directory:
            data = Path(directory) / "bird.jsonl"
            rows = [
                {**_task(1, "db-a", False), "amb_user_query": "List all active customers.", "sol_sql": "SECRET"},
                {**_task(2, "db-b", False), "amb_user_query": "Update every inactive customer.", "sol_sql": "SECRET"},
                {**_task(3, "db-c", False), "amb_user_query": "Show the total balance by region.", "sol_sql": "SECRET"},
            ]
            data.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")
            manifest = create_oneshot_readonly_manifest(data, count=2, seed=7)

        self.assertEqual(manifest.benchmark, "BIRD-INTERACT-ONESHOT-READONLY")
        self.assertNotIn("task-2", manifest.task_ids)
        self.assertEqual(set(manifest.task_ids), {"task-1", "task-3"})
        self.assertNotIn("SECRET", json.dumps(manifest.to_dict()))

    def test_read_only_classifier_rejects_explicit_mutations(self):
        writable = load_tasks_from_rows(
            [{**_task(1, "db", False), "amb_user_query": "Delete all expired temporary records."}]
        )[0]
        readable = load_tasks_from_rows(
            [{**_task(2, "db", False), "amb_user_query": "Which records are expired?"}]
        )[0]
        programming = load_tasks_from_rows(
            [{**_task(3, "db", False), "amb_user_query": "I need a function that calculates a risk score."}]
        )[0]
        self.assertFalse(is_read_only_request(writable))
        self.assertTrue(is_read_only_request(readable))
        self.assertFalse(is_read_only_request(programming))

    def test_summary_reports_official_and_cost_metrics(self):
        records = [
            BirdRunRecord(
                backend="our",
                mode="a-interact",
                task_id="a",
                database="db",
                elapsed_seconds=2.0,
                phase1_passed=True,
                total_reward=0.7,
                bird_coins_used=6.0,
                input_tokens=1_000_000,
                output_tokens=100_000,
            ),
            BirdRunRecord(
                backend="our",
                mode="a-interact",
                task_id="b",
                database="db",
                elapsed_seconds=4.0,
                phase2_passed=True,
                total_reward=0.3,
                bird_coins_used=8.0,
                error_class="execution",
            ),
        ]
        summary = summarize(records, RunPricing(input_per_million=2, output_per_million=8))["our:a-interact"]
        self.assertEqual(summary["phase1_success_rate"], 0.5)
        self.assertEqual(summary["phase2_success_rate"], 0.5)
        self.assertEqual(summary["average_reward"], 0.5)
        self.assertEqual(summary["latency_seconds"]["p50"], 3.0)
        self.assertEqual(summary["api_cost_usd"], 2.8)

    def test_summary_deduplicates_interrupted_attempt_without_losing_failure_audit(self):
        complete = BirdRunRecord(
            backend="our",
            mode="c-interact",
            task_id="same-task",
            database="db",
            elapsed_seconds=3.0,
            phase1_passed=True,
            total_reward=0.7,
            metadata={"run_id": "first"},
        )
        interrupted = BirdRunRecord(
            backend="our",
            mode="c-interact",
            task_id="same-task",
            database="db",
            elapsed_seconds=4.0,
            error_class="infra_failure",
            metadata={"run_id": "retry"},
        )
        summary = summarize([complete, interrupted])
        row = summary["our:c-interact"]
        self.assertEqual(row["task_count"], 1)
        self.assertEqual(row["phase1_success_rate"], 1.0)
        self.assertEqual(summary["_run_audit"]["duplicate_attempt_count"], 1)

    def test_replicate_summary_keeps_independent_runs_and_retries(self):
        rows = []
        for run_id, passed in (("run-01", True), ("run-02", False)):
            for task_id in ("a", "b"):
                rows.append(
                    BirdRunRecord(
                        backend="our",
                        mode="a-interact",
                        task_id=task_id,
                        database="db",
                        elapsed_seconds=2.0 if passed else 4.0,
                        phase1_passed=passed,
                        total_reward=0.7 if passed else 0.0,
                        input_tokens=100,
                        output_tokens=10,
                        metadata={"run_id": run_id, "model": "claude-sonnet-5"},
                    )
                )
        # The service error is retained in raw data but the subsequent valid
        # record for run-01/task-a is the only reportable measurement.
        rows.insert(
            0,
            BirdRunRecord(
                backend="our",
                mode="a-interact",
                task_id="a",
                database="db",
                elapsed_seconds=1.0,
                error_class="infra_failure",
                metadata={"run_id": "run-01", "model": "claude-sonnet-5"},
            ),
        )
        summary = summarize_replicates(
            rows,
            expected_replicates=2,
            expected_task_count=2,
            pricing=RunPricing(input_per_million=2, output_per_million=10),
        )
        result = summary["our:a-interact:claude-sonnet-5"]
        self.assertEqual(result["complete_run_count"], 2)
        self.assertEqual(result["run_count"], 2)
        self.assertEqual(result["metrics"]["phase1_success_rate"]["mean"], 0.5)
        self.assertEqual(result["metrics"]["phase1_success_rate"]["min"], 0.0)
        self.assertEqual(result["metrics"]["phase1_success_rate"]["max"], 1.0)
        self.assertEqual(summary["_run_audit"]["duplicate_attempt_count"], 1)

    def test_semantic_checks_tolerate_non_query_sql_block(self):
        sql = (
            "ALTER TABLE signals ADD COLUMN is_analyzable BOOLEAN; "
            "CREATE OR REPLACE FUNCTION set_flag() RETURNS TRIGGER AS $$ "
            "BEGIN RETURN NEW; END; $$ LANGUAGE plpgsql; "
            "UPDATE signals SET is_analyzable = TRUE;"
        )
        contract = {
            "evidence_ledger": {
                "formula_requirements": [
                    {"name": "metric", "required_identifiers": ["signals"], "canonical_alias": "metric"}
                ]
            }
        }
        issues = InteractiveSQLAgent._semantic_submission_issues(
            {"action": "submit_sql", "arguments": {"sql": sql}}, contract
        )
        self.assertIsInstance(issues, list)
        self.assertEqual(InteractiveSQLAgent._projected_columns(sql), [])

    def test_resume_retries_incomplete_attempts(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from tableflow_bench.extraction.bird_interact.execution import _completed_task_ids

        complete = BirdRunRecord(
            backend="our", mode="c-interact", task_id="complete", database="db", elapsed_seconds=1.0
        )
        failed = BirdRunRecord(
            backend="our", mode="c-interact", task_id="retry", database="db", elapsed_seconds=1.0,
            error_class="infra_failure", error="connection refused"
        )
        quota_failed = BirdRunRecord(
            backend="our", mode="c-interact", task_id="quota", database="db", elapsed_seconds=1.0,
            error_class="quota_exhausted", error="insufficient quota"
        )
        usage_failed = BirdRunRecord(
            backend="our", mode="c-interact", task_id="usage", database="db", elapsed_seconds=1.0,
            error_class="usage_unavailable", error="missing usage"
        )
        with TemporaryDirectory() as directory:
            output = Path(directory) / "records.jsonl"
            output.write_text(
                "\n".join(
                    json.dumps(record.to_dict())
                    for record in (complete, failed, quota_failed, usage_failed)
                ) + "\n",
                encoding="utf-8",
            )
            self.assertEqual(_completed_task_ids(output), {"complete"})

    def test_resume_accepts_utf8_bom(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from tableflow_bench.extraction.bird_interact.execution import _completed_task_ids

        with TemporaryDirectory() as directory:
            output = Path(directory) / "records.jsonl"
            output.write_text(
                json.dumps({"task_id": "complete", "error_class": None}) + "\n",
                encoding="utf-8-sig",
            )
            self.assertEqual(_completed_task_ids(output), {"complete"})

    def test_our_preflight_accepts_generic_action_bridge(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import patch

        with TemporaryDirectory() as directory:
            data = Path(directory) / "bird.jsonl"
            data.write_text(
                json.dumps({**_task(1, "db", True), "sol_sql": "SELECT 1"}) + "\n",
                encoding="utf-8",
            )
            with patch(
                "tableflow_bench.extraction.bird_interact.preflight.shutil.which",
                return_value=None,
            ):
                claude = run_preflight(
                    data_path=data, mode="c-interact", backend="claude-code"
                )
            our = run_preflight(data_path=data, mode="c-interact", backend="our")
            self.assertFalse(claude.passed)
            self.assertTrue(our.passed)
            self.assertIn(
                "tableflow_action_bridge",
                {check["name"] for check in our.checks if check["status"] == "pass"},
            )

    def test_preflight_rejects_user_simulator_fallback_response(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import patch

        from tableflow_bench.extraction.bird_interact.services import BirdServiceClient

        with TemporaryDirectory() as directory:
            data = Path(directory) / "bird.jsonl"
            data.write_text(
                json.dumps({**_task(1, "db", True), "sol_sql": "SELECT 1"}) + "\n",
                encoding="utf-8",
            )
            with patch.object(BirdServiceClient, "initialize"), patch.object(
                BirdServiceClient, "schema", return_value="CREATE TABLE records (id INT);"
            ), patch.object(BirdServiceClient, "execute", return_value={"success": True}), patch.object(
                BirdServiceClient, "ask_user", return_value="I'm not sure I understand your question."
            ), patch.object(BirdServiceClient, "cleanup"), patch(
                run_preflight.__module__ + "._get_json", return_value={"status": "ok"}
            ):
                report = run_preflight(
                    data_path=data,
                    mode="c-interact",
                    backend="our",
                    service_urls={"db_service": "http://example.invalid", "user_service": "http://example.invalid"},
                )
        simulator_check = next(check for check in report.checks if check["name"] == "official_user_simulator")
        self.assertEqual(simulator_check["status"], "fail")

    def test_preflight_uses_a_focused_business_ambiguity_for_simulator_probe(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import patch

        from tableflow_bench.extraction.bird_interact.services import BirdServiceClient

        task = {
            **_task(1, "db", True),
            "sol_sql": "SELECT 1",
            "user_query_ambiguity": {
                "critical_ambiguity": [{"term": "active customer"}],
            },
        }
        with TemporaryDirectory() as directory:
            data = Path(directory) / "bird.jsonl"
            data.write_text(json.dumps(task) + "\n", encoding="utf-8")
            with patch.object(BirdServiceClient, "initialize"), patch.object(
                BirdServiceClient, "schema", return_value="CREATE TABLE records (id INT);"
            ), patch.object(BirdServiceClient, "execute", return_value={"success": True}), patch.object(
                BirdServiceClient, "ask_user", return_value="An active customer has a current subscription."
            ) as ask_user, patch.object(BirdServiceClient, "cleanup"), patch(
                run_preflight.__module__ + "._get_json", return_value={"status": "ok"}
            ):
                run_preflight(
                    data_path=data,
                    mode="c-interact",
                    backend="our",
                    service_urls={"db_service": "http://example.invalid", "user_service": "http://example.invalid"},
                )
        self.assertIn("active customer", ask_user.call_args.args[1])

    def test_product_schema_payload_retains_generic_semantic_context(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from tableflow.extraction.tools.core_tools import CoreToolContext

        with TemporaryDirectory() as directory:
            data = Path(directory) / "records.csv"
            data.write_text("customer_id,status\n1,active\n", encoding="utf-8")
            context = CoreToolContext(
                question="List active customers.",
                datasource_specs=[
                    {
                        "name": "records",
                        "type": "csv",
                        "connection_config": {"file_path": str(data)},
                    }
                ],
                semantic_context="Customer ID is the stable business identifier.",
            )
        self.assertEqual(
            context.schema_payload()["semantic_context"],
            "Customer ID is the stable business identifier.",
        )
        self.assertEqual(context.schema_payload()["sql_dialect"], "duckdb")

    def test_fast_prompt_uses_runtime_sql_dialect(self):
        from tableflow.extraction.agents.openai_sql_agent import OpenAISQLAgent

        self.assertIn("PostgreSQL-compatible", OpenAISQLAgent._system_prompt("postgres"))
        self.assertIn("DuckDB-compatible", OpenAISQLAgent._system_prompt("duckdb"))

    def test_sdk_prompt_includes_fair_deterministic_planning_evidence(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from tableflow.extraction.agents.sql_agent import ClaudeSQLAgent
        from tableflow.extraction.config import ExtractionConfig
        from tableflow.extraction.tools.core_tools import CoreToolContext

        with TemporaryDirectory() as directory:
            data = Path(directory) / "records.csv"
            data.write_text("customer_id,status\n1,active\n", encoding="utf-8")
            context = CoreToolContext(
                question="List active customers.",
                datasource_specs=[
                    {"name": "records", "type": "csv", "connection_config": {"file_path": str(data)}}
                ],
            )
            agent = ClaudeSQLAgent(ExtractionConfig(settings_path=None))
            prompt = agent._prompt(
                "List active customers.", context,
                planning_evidence=agent._planning_evidence(context),
            )
        self.assertIn("Deterministic planning evidence", prompt)
        self.assertIn("fairness_note", prompt)

    def test_preflight_rejects_a_healthy_service_with_missing_schema(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import patch

        with TemporaryDirectory() as directory:
            data = Path(directory) / "bird.jsonl"
            data.write_text(
                json.dumps({**_task(1, "db", False), "sol_sql": "SELECT 1"}) + "\n",
                encoding="utf-8",
            )
            with (
                patch(
                    "tableflow_bench.extraction.bird_interact.preflight._get_json",
                    return_value={"status": "healthy"},
                ),
                patch(
                    "tableflow_bench.extraction.bird_interact.preflight.BirdServiceClient",
                    MissingSchemaClient,
                ),
            ):
                report = run_preflight(
                    data_path=data,
                    mode="a-interact",
                    service_urls={
                        "db_service": "http://db",
                        "user_service": "http://user",
                    },
                )
        lifecycle = next(
            check for check in report.checks if check["name"] == "official_lifecycle"
        )
        self.assertFalse(report.passed)
        self.assertEqual(lifecycle["status"], "fail")

    def test_runner_uses_official_phase_contract_without_model_calls(self):
        task = load_tasks_from_rows([{**_task(1, "db", True), "sol_sql": "SELECT 1"}])[0]
        client = FakeBirdClient()
        record = BirdRunner(client=client).run(task=task, mode="a-interact", agent=SubmitAgent())
        self.assertTrue(record.phase1_passed)
        self.assertTrue(record.phase2_passed)
        self.assertEqual(record.total_reward, 1.0)
        self.assertEqual(record.bird_coins_used, 6.0)
        self.assertEqual([row["action"] for row in record.actions], ["submit_sql", "submit_sql"])
        self.assertEqual(client.cleaned, ["task-1"])

    def test_agent_budget_failure_is_not_infrastructure_and_keeps_coin_usage(self):
        task = load_tasks_from_rows(
            [
                {
                    **_task(1, "db", True),
                    "sol_sql": "SELECT 1",
                    "user_query_ambiguity": {"critical_ambiguity": [{"id": 1}]},
                }
            ]
        )[0]
        record = BirdRunner(client=FakeBirdClient()).run(
            task=task,
            mode="a-interact",
            agent=AskForeverAgent(),
        )
        self.assertEqual(record.error_class, "agent_failure")
        self.assertGreater(record.bird_coins_used, 0)
        self.assertEqual(
            record.bird_coins_used,
            sum(row["bird_coin_cost"] for row in record.actions),
        )
        # The runner now reserves a final submit before optional exploration.
        self.assertEqual(record.bird_coins_used, 8.0)

    def test_official_ambiguity_controls_c_budget_without_reaching_agent(self):
        task = load_tasks_from_rows(
            [
                {
                    **_task(1, "db", True),
                    "sol_sql": "SELECT 1",
                    "user_query_ambiguity": {"critical_ambiguity": [{"id": 1}]},
                    "knowledge_ambiguity": [{"deleted_knowledge": 1}],
                }
            ]
        )[0]
        record = BirdRunner(client=FakeBirdClient()).run(
            task=task,
            mode="c-interact",
            agent=AskForeverAgent(),
        )
        self.assertEqual(record.error_class, "agent_failure")
        self.assertEqual(len(record.actions), 5)

    def test_disabled_clarification_never_exposes_ask_user(self):
        task = load_tasks_from_rows([_task(1, "db", False)])[0]
        agent = CaptureAllowedActionsAgent()
        BirdRunner(
            client=FakeBirdClient(), clarification_policy="disabled"
        ).run(task=task, mode="c-interact", agent=agent)
        self.assertTrue(agent.allowed_actions)
        self.assertTrue(
            all(actions == ["submit_sql"] for actions in agent.allowed_actions)
        )

    def test_action_protocol_error_is_an_agent_failure_not_infrastructure(self):
        class InvalidProtocolAgent:
            backend_name = "invalid-protocol"

            def next_action(self, _state):
                raise BirdActionProtocolError("invalid action output")

        task = load_tasks_from_rows([_task(1, "db", False)])[0]
        record = BirdRunner(client=FakeBirdClient()).run(
            task=task, mode="c-interact", agent=InvalidProtocolAgent()
        )
        self.assertEqual(record.error_class, "agent_failure")
        self.assertIn("invalid action", record.error)

    def test_provider_quota_rejection_is_not_retriable_infrastructure(self):
        class QuotaRejectedAgent:
            backend_name = "quota-rejected"

            def next_action(self, _state):
                raise RuntimeError(
                    "API Error: 403 chat pre-consumed quota failed, user quota: $0.01"
                )

        task = load_tasks_from_rows([_task(1, "db", False)])[0]
        record = BirdRunner(client=FakeBirdClient()).run(
            task=task, mode="c-interact", agent=QuotaRejectedAgent()
        )
        self.assertEqual(record.error_class, "quota_exhausted")
        self.assertIn("pre-consumed quota", record.error)

    def test_provider_insufficient_user_quota_is_not_retriable(self):
        class QuotaRejectedAgent:
            backend_name = "quota-rejected"

            def next_action(self, _state):
                raise RuntimeError('{"code":"insufficient_user_quota"}')

        task = load_tasks_from_rows([_task(1, "db", False)])[0]
        record = BirdRunner(client=FakeBirdClient()).run(
            task=task, mode="c-interact", agent=QuotaRejectedAgent()
        )
        self.assertEqual(record.error_class, "quota_exhausted")

    def test_provider_content_filter_is_counted_as_model_outcome(self):
        class RefusedAgent:
            backend_name = "codex"

            def next_action(self, _state):
                raise RuntimeError('{"detail":"upstream_content_filter"}')

        task = load_tasks_from_rows([_task(1, "db", False)])[0]
        record = BirdRunner(client=FakeBirdClient()).run(
            task=task, mode="c-interact", agent=RefusedAgent()
        )
        self.assertEqual(record.error_class, "provider_refusal")

    def test_repeated_empty_provider_output_is_counted_as_model_outcome(self):
        class EmptyOutputAgent:
            backend_name = "codex"

            def next_action(self, _state):
                raise RuntimeError('{"detail":"upstream_empty_response_after_protocol_retry"}')

        task = load_tasks_from_rows([_task(1, "db", False)])[0]
        record = BirdRunner(client=FakeBirdClient()).run(
            task=task, mode="c-interact", agent=EmptyOutputAgent()
        )
        self.assertEqual(record.error_class, "model_protocol_failure")

    def test_headless_cli_budget_expiry_is_not_retried_as_infrastructure(self):
        class TimedOutAgent:
            backend_name = "codex"

            def next_action(self, _state):
                raise RuntimeError(
                    "Headless CLI exceeded its 600s timeout; "
                    "the CLI process tree was terminated."
                )

        task = load_tasks_from_rows([_task(1, "db", False)])[0]
        record = BirdRunner(client=FakeBirdClient()).run(
            task=task, mode="c-interact", agent=TimedOutAgent()
        )
        self.assertEqual(record.error_class, "agent_timeout")

    def test_bulk_knowledge_is_compacted_only_in_agent_context(self):
        response = {
            "knowledge": json.dumps(
                [
                    {"knowledge": "Margin definition", "definition": "long formula"},
                    {"knowledge": "Customer rule", "definition": "another long formula"},
                ]
            )
        }
        compact = _context_safe_tool_response(
            "get_all_knowledge_definitions", response
        )
        self.assertEqual(
            compact["knowledge_catalog"], ["Margin definition", "Customer rule"]
        )
        self.assertIn("get_knowledge_definition", compact["context_note"])
        self.assertEqual(
            _context_safe_tool_response("get_schema", response), response
        )

    def test_schema_context_keeps_ddl_and_drops_repeated_samples(self):
        response = {
            "schema": (
                'CREATE TABLE "orders" (id integer PRIMARY KEY);\n\n'
                "First 3 rows:\nid\n1\n2\n3\n\n\n"
                'CREATE TABLE "customers" (id integer PRIMARY KEY);\n\n'
                "First 3 rows:\nid\n4\n5\n6\n"
            )
        }
        compact = _context_safe_tool_response("get_schema", response)["schema"]
        self.assertIn('CREATE TABLE "orders"', compact)
        self.assertIn('CREATE TABLE "customers"', compact)
        self.assertNotIn("First 3 rows:", compact)
        self.assertIn("execute_sql", compact)

    def test_bulk_column_meanings_are_reduced_to_a_retrievable_catalog(self):
        response = {
            "column_meanings": json.dumps(
                {
                    "db|orders|amount": "Long numeric amount description",
                    "db|orders|created_at": "Long timestamp description",
                }
            )
        }
        compact = _context_safe_tool_response(
            "get_all_column_meanings", response
        )
        self.assertEqual(
            compact["column_catalog"],
            ["db|orders|amount", "db|orders|created_at"],
        )
        self.assertIn("get_column_meaning", compact["context_note"])

    def test_non_json_provider_response_keeps_a_safe_diagnostic_preview(self):
        from unittest.mock import Mock, patch

        agent = object.__new__(InteractiveSQLAgent)
        agent.api_base = "http://gateway/v1"
        agent.api_key = "test-key"
        agent.model = "test-model"
        agent.timeout_seconds = 1.0
        agent.disable_reasoning = False
        agent.structured_output_mode = "prompt"
        invalid = Mock(status_code=200, text="upstream temporarily unavailable")
        invalid.json.side_effect = ValueError("not json")
        with patch(
            "tableflow.extraction.agents.interactive_sql_agent.requests.post",
            return_value=invalid,
        ), patch("tableflow.extraction.agents.interactive_sql_agent.time.sleep"):
            with self.assertRaisesRegex(
                RuntimeError, "upstream temporarily unavailable"
            ):
                agent._request_json([], max_tokens=20)

    def test_interactive_agent_accepts_unexpected_sse_completion_framing(self):
        from unittest.mock import Mock, patch

        agent = object.__new__(InteractiveSQLAgent)
        agent.api_base = "http://gateway/v1"
        agent.api_key = "test-key"
        agent.model = "test-model"
        agent.timeout_seconds = 1.0
        agent.disable_reasoning = False
        agent.structured_output_mode = "prompt"
        streamed = Mock(status_code=200)
        streamed.json.side_effect = ValueError("not a single JSON body")
        streamed.text = (
            'data: {"choices":[{"delta":{"content":"{\\"action\\":\\"get_schema\\","}}]}\n'
            'data: {"choices":[{"delta":{"content":"\\"arguments\\":{}}"},"finish_reason":"stop"}]}\n'
            'data: {"usage":{"prompt_tokens":4,"completion_tokens":2}}\n'
            "data: [DONE]"
        )
        with patch(
            "tableflow.extraction.agents.interactive_sql_agent.requests.post",
            return_value=streamed,
        ):
            payload, usage = agent._request_json([], max_tokens=20)
        self.assertEqual(payload["action"], "get_schema")
        self.assertEqual(usage["input_tokens"], 4)

    def test_runtime_feedback_does_not_repeat_unchanged_planning_artifacts(self):
        agent = object.__new__(InteractiveSQLAgent)
        session = type("Session", (), {
            "semantic_contract": {"required_slots": ["grain"]},
            "query_spec": {"entity_grain": "customer"},
            "active_repair_plan": {},
        })()
        turn = type("Turn", (), {
            "objective": "List customers",
            "feedback": "schema returned",
            "allowed_actions": ("submit_sql",),
            "budget_remaining": 8,
            "reserved_submit_budget": 2,
            "submission_remaining": 1,
            "clarification_remaining": 0,
            "debug_attempt": False,
            "history": ({"action": "get_schema", "response": {"schema": "DDL"}},),
        })()
        payload = agent._runtime_feedback(turn, session, {"failure_class": "none"})
        self.assertNotIn("semantic_contract", payload)
        self.assertNotIn("grounded_query_spec", payload)
        self.assertNotIn("repair_packet", payload)

    def test_c_interact_debug_retains_remaining_clarification_action(self):
        runner = BirdRunner(client=FakeBirdClient())
        self.assertEqual(
            runner._c_allowed_actions(1, 1, debug=True),
            ["ask_user", "submit_sql"],
        )
        self.assertEqual(
            runner._c_allowed_actions(2, 1, debug=True), ["submit_sql"]
        )

    def test_a_interact_reserves_current_and_follow_up_submissions(self):
        task = load_tasks_from_rows([_task(1, "db", True)])[0]
        agent = CaptureAllowedActionsAgent()
        BirdRunner(client=FakeBirdClient()).run(
            task=task, mode="a-interact", agent=agent
        )
        self.assertEqual(agent.reserves[0], 6.0)
        self.assertIn("submit_sql", agent.allowed_actions[0])
        self.assertNotIn(
            "execute_sql", BirdRunner._affordable_a_actions(6.0, 6.0)
        )

    def test_a_interact_stops_after_two_rejected_submissions_without_budget_failure(self):
        task = load_tasks_from_rows([_task(1, "db", False)])[0]
        record = BirdRunner(client=RejectingBirdClient()).run(
            task=task, mode="a-interact", agent=SubmitAgent()
        )
        self.assertIsNone(record.error_class)
        self.assertFalse(record.phase1_passed)
        self.assertEqual(
            [row["action"] for row in record.actions],
            ["submit_sql", "submit_sql"],
        )

    def test_agent_never_receives_controlled_ground_truth(self):
        task = load_tasks_from_rows(
            [
                {
                    **_task(1, "db", False),
                    "sol_sql": "SECRET",
                    "test_cases": ["SECRET"],
                    "difficulty_tier": "private-level",
                    "follow_up": {"query": "SECRET", "sol_sql": "SECRET"},
                }
            ]
        )[0]
        client = FakeBirdClient()
        agent = InspectTaskAgent()
        BirdRunner(client=client).run(task=task, mode="c-interact", agent=agent)
        self.assertNotIn("sol_sql", agent.seen_raw)
        self.assertNotIn("test_cases", agent.seen_raw)
        self.assertNotIn("difficulty_tier", agent.seen_raw)
        self.assertNotIn("SECRET", json.dumps(agent.seen_raw))
        self.assertEqual(agent.initial_context["schema"], "CREATE TABLE t(id INT)")

    def test_cli_parser_extracts_action_and_usage_once(self):
        stdout = json.dumps(
            {
                "result": json.dumps(
                    {"action": "submit_sql", "arguments": {"sql": "SELECT 1"}}
                ),
                "model": "claude-sonnet-5",
                "usage": {"input_tokens": 10, "output_tokens": 3},
                "modelUsage": {
                    "claude-sonnet-5": {"input_tokens": 10, "output_tokens": 3}
                },
            }
        )
        action, usage, model = _parse_cli_output(stdout)
        self.assertEqual(action["action"], "submit_sql")
        self.assertEqual(usage["input_tokens"], 10)
        self.assertEqual(model, "claude-sonnet-5")

    def test_cli_parser_extracts_action_from_nested_output_event(self):
        stdout = json.dumps(
            {
                "output": [
                    {
                        "message": {
                            "content": [
                                {
                                    "type": "output_text",
                                    "text": json.dumps(
                                        {
                                            "action": "get_schema",
                                            "arguments": {},
                                        }
                                    ),
                                }
                            ]
                        }
                    }
                ],
                "usage": {"input_tokens": 10, "output_tokens": 3},
            }
        )
        action, usage, _ = _parse_cli_output(stdout)
        self.assertEqual(action["action"], "get_schema")
        self.assertEqual(usage["input_tokens"], 10)

    def test_headless_adapter_retries_one_invalid_action_shape_and_keeps_usage(self):
        from unittest.mock import Mock, patch

        task = load_tasks_from_rows([_task(1, "db", False)])[0]
        state = BirdTurnState(
            "c-interact", task, 1, "question", ["submit_sql"], objective="question"
        )
        adapter = object.__new__(HeadlessCLIAdapter)
        adapter.backend_name = "test-cli"
        adapter.executable = "test-cli"
        adapter.model = "test-model"
        adapter.command_args = ()
        adapter.api_base = None
        adapter.api_key = None
        adapter.timeout_seconds = 1.0
        adapter.prompt_via_stdin = True
        adapter.input_includes_cached = False
        adapter.runtime_metadata = {}
        invalid = Mock(returncode=0, stderr="")
        invalid.stdout = json.dumps(
            {"result": "I need more time.", "usage": {"input_tokens": 2, "output_tokens": 1}}
        )
        valid = Mock(returncode=0, stderr="")
        valid.stdout = json.dumps(
            {
                "result": json.dumps(
                    {"action": "submit_sql", "arguments": {"sql": "SELECT 1"}}
                ),
                "usage": {"input_tokens": 3, "output_tokens": 2},
            }
        )
        with (
            patch(
                "tableflow_bench.extraction.bird_interact.adapters._run_cli_with_timeout",
                side_effect=[invalid, valid],
            ) as run,
        ):
            action, usage = adapter.next_action(state)
        self.assertEqual(action.name, "submit_sql")
        self.assertEqual(usage["input_tokens"], 5)
        self.assertEqual(usage["output_tokens"], 3)
        self.assertEqual(run.call_count, 2)
        self.assertEqual(adapter.runtime_metadata["output_protocol_retries"], 1)

    def test_windows_command_shim_uses_cmd(self):
        from unittest.mock import patch

        with patch("tableflow_bench.extraction.bird_interact.adapters.os.name", "nt"):
            command = _platform_command([r"C:\npm\codex.CMD", "--version"])
        self.assertEqual(command[1:4], ["/d", "/s", "/c"])
        self.assertEqual(command[-1], r"C:\npm\codex.CMD --version")

    def test_windows_powershell_shim_uses_powershell_host(self):
        from unittest.mock import patch

        with patch("tableflow_bench.extraction.bird_interact.adapters.os.name", "nt"):
            command = _platform_command([r"D:\cli\claude.ps1", "--version"])
        self.assertIn("powershell", command[0].lower())
        self.assertEqual(command[-3:], ["-File", r"D:\cli\claude.ps1", "--version"])

    def test_codex_proxy_records_real_upstream_gateway(self):
        from unittest.mock import patch

        with (
            patch.dict(
                "os.environ",
                {"BIRD_CODEX_API_BASE": "http://127.0.0.1:4011/v1"},
            ),
            patch(
                "tableflow_bench.extraction.bird_interact.adapters.shutil.which",
                return_value=r"C:\npm\codex.CMD",
            ),
            patch(
                "tableflow_bench.extraction.bird_interact.adapters._command_version",
                return_value="codex-cli 0.147.0",
            ),
        ):
            adapter = CodexAdapter(
                model="claude-sonnet-5",
                api_base="https://gateway.example/v1",
                api_key="not-a-real-key",
            )
        self.assertEqual(adapter.api_base, "http://127.0.0.1:4011/v1")
        self.assertTrue(adapter.input_includes_cached)
        self.assertEqual(
            adapter.runtime_metadata["gateway_upstream_host"], "gateway.example"
        )

    def test_codex_uses_a_dedicated_deepseek_bridge_when_configured(self):
        with patch.dict(
            "os.environ",
            {
                "BIRD_CODEX_API_BASE": "http://127.0.0.1:4011/v1",
                "BIRD_CODEX_DEEPSEEK_API_BASE": "http://127.0.0.1:4019/v1",
            },
            clear=True,
        ):
            deepseek_base, deepseek_kind = _codex_bridge_base(
                "deepseek-v4-flash", "https://gateway.example/v1"
            )
            gpt_base, gpt_kind = _codex_bridge_base(
                "gpt-5.6-terra", "https://gateway.example/v1"
            )
        self.assertEqual(deepseek_base, "http://127.0.0.1:4019/v1")
        self.assertEqual(deepseek_kind, "responses_to_chat_completions")
        self.assertEqual(gpt_base, "http://127.0.0.1:4011/v1")
        self.assertEqual(gpt_kind, "responses_to_gateway")

    def test_codex_minimal_tools_are_an_explicit_bird_only_option(self):
        with (
            patch.dict("os.environ", {"BIRD_CODEX_MINIMAL_TOOLS": "1"}, clear=True),
            patch(
                "tableflow_bench.extraction.bird_interact.adapters.shutil.which",
                return_value=r"C:\\npm\\codex.CMD",
            ),
            patch(
                "tableflow_bench.extraction.bird_interact.adapters._command_version",
                return_value="codex-cli 0.147.0",
            ),
        ):
            adapter = CodexAdapter(model="deepseek-v4-flash")
        self.assertTrue(adapter.runtime_metadata["minimal_codex_tools"])
        self.assertEqual(
            [item for item in adapter.command_args if item == "--disable"].count("--disable"),
            4,
        )
        for feature in ("apps", "browser_use", "computer_use", "shell_tool"):
            self.assertIn(feature, adapter.command_args)

    def test_codex_action_schema_matches_the_current_runner_allowlist(self):
        from tableflow_bench.extraction.bird_interact.adapters import _bird_action_output_schema

        schema = _bird_action_output_schema(["get_schema", "submit_sql"])
        self.assertEqual(schema["properties"]["action"]["enum"], ["get_schema", "submit_sql"])
        self.assertEqual(schema["required"], ["action", "arguments"])
        self.assertTrue(schema["properties"]["arguments"]["additionalProperties"])

    def test_claude_bare_mode_is_an_explicit_bird_only_option(self):
        from unittest.mock import patch

        with (
            patch.dict("os.environ", {"BIRD_CLAUDE_BARE_MODE": "1"}, clear=True),
            patch(
                "tableflow_bench.extraction.bird_interact.adapters.shutil.which",
                return_value=r"C:\\npm\\claude.CMD",
            ),
            patch(
                "tableflow_bench.extraction.bird_interact.adapters._command_version",
                return_value="claude-code 2.1.226",
            ),
        ):
            adapter = ClaudeCodeAdapter(model="deepseek-v4-flash")
        self.assertTrue(adapter.runtime_metadata["claude_bare_mode"])
        self.assertIn("--bare", adapter.command_args)

    def test_claude_code_uses_an_anthropic_to_openai_protocol_bridge_when_configured(self):
        from unittest.mock import patch

        with (
            patch.dict(
                "os.environ",
                {"BIRD_CLAUDE_API_BASE": "http://127.0.0.1:4013/v1"},
            ),
            patch(
                "tableflow_bench.extraction.bird_interact.adapters.shutil.which",
                return_value=r"C:\\npm\\claude.CMD",
            ),
            patch(
                "tableflow_bench.extraction.bird_interact.adapters._command_version",
                return_value="claude-code 2.1.220",
            ),
        ):
            adapter = ClaudeCodeAdapter(
                model="gpt-5.6-terra",
                api_base="https://gateway.example/v1",
                api_key="not-a-real-key",
            )
            claude_adapter = ClaudeCodeAdapter(
                model="claude-sonnet-5",
                api_base="https://gateway.example/v1",
                api_key="not-a-real-key",
            )
        self.assertEqual(adapter.api_base, "http://127.0.0.1:4013/v1")
        self.assertEqual(
            adapter.runtime_metadata["gateway_protocol_bridge"],
            "anthropic_messages_to_openai",
        )
        self.assertEqual(claude_adapter.api_base, "http://127.0.0.1:4013/v1")
        self.assertEqual(
            claude_adapter.runtime_metadata["gateway_protocol_bridge"],
            "anthropic_messages_to_openai",
        )

    def test_claude_messages_bridge_preserves_text_without_tools(self):
        translated = messages_to_chat(
            {
                "model": "deepseek-v4-flash",
                "max_tokens": 32,
                "system": "Return one action.",
                "messages": [{"role": "user", "content": [{"type": "text", "text": "List orders."}]}],
            }
        )
        self.assertEqual(translated["model"], "deepseek-v4-flash")
        self.assertEqual(translated["messages"][0], {"role": "system", "content": "Return one action."})
        self.assertEqual(translated["messages"][1], {"role": "user", "content": "List orders."})
        wrapped = chat_to_messages(
            {"choices": [{"message": {"content": "{\\\"action\\\": \\\"submit_sql\\\"}"}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 5, "completion_tokens": 3}},
            model="deepseek-v4-flash",
        )
        self.assertEqual(wrapped["content"][0]["text"], "{\\\"action\\\": \\\"submit_sql\\\"}")
        self.assertEqual(wrapped["usage"], {"input_tokens": 5, "output_tokens": 3})

    def test_claude_messages_bridge_can_fold_system_for_user_assistant_only_gateway(self):
        with patch.dict(os.environ, {"TABLEFLOW_CHAT_USER_ASSISTANT_ONLY": "1"}):
            translated = messages_to_chat(
                {
                    "model": "deepseek-v4-flash",
                    "max_tokens": 32,
                    "system": "Return one action.",
                    "messages": [{"role": "user", "content": "List orders."}],
                }
            )
        self.assertEqual(translated["messages"], [{"role": "user", "content": "Return one action.\n\nList orders."}])

    def test_claude_messages_bridge_folds_tool_history_for_restricted_gateway(self):
        with patch.dict(os.environ, {"TABLEFLOW_CHAT_USER_ASSISTANT_ONLY": "1"}):
            translated = messages_to_chat(
                {
                    "model": "deepseek-v4-flash",
                    "max_tokens": 32,
                    "messages": [
                        {"role": "user", "content": "Inspect the project."},
                        {
                            "role": "assistant",
                            "content": [{"type": "tool_use", "id": "call_1", "name": "exec", "input": {"command": "dir"}}],
                        },
                        {"role": "tool", "tool_call_id": "call_1", "content": "TASK.md contents"},
                    ],
                }
            )
        self.assertEqual(["user", "assistant", "user"], [message["role"] for message in translated["messages"]])
        self.assertIn("Requested tool call", translated["messages"][1]["content"])
        self.assertIn("TASK.md contents", translated["messages"][2]["content"])

    def test_claude_messages_bridge_translates_native_mcp_tool_round_trip(self):
        translated = messages_to_chat(
            {
                "model": "gpt-5.6-terra",
                "max_tokens": 64,
                "messages": [
                    {"role": "user", "content": "Inspect the database."},
                    {
                        "role": "assistant",
                        "content": [
                            {
                                "type": "tool_use",
                                "id": "call_schema",
                                "name": "mcp__bird__get_schema",
                                "input": {},
                            }
                        ],
                    },
                    {
                        "role": "user",
                        "content": [{"type": "tool_result", "tool_use_id": "call_schema", "content": "CREATE TABLE t(id int)"}],
                    },
                ],
                "tools": [{"name": "mcp__bird__get_schema", "description": "schema", "input_schema": {"type": "object", "properties": {}}}],
            }
        )
        self.assertEqual(translated["tools"][0]["function"]["name"], "mcp__bird__get_schema")
        self.assertEqual(translated["messages"][1]["tool_calls"][0]["id"], "call_schema")
        self.assertEqual(translated["messages"][2]["role"], "tool")

    def test_deepseek_action_transport_controls_are_shared_by_cli_bridges(self):
        with patch.dict(
            "os.environ",
            {
                "BIRD_CLI_ACTION_MAX_TOKENS": "4000",
                "BIRD_DISABLE_REASONING_MODELS": "deepseek-v4-flash",
            },
            clear=True,
        ):
            claude_request = messages_to_chat(
                {
                    "model": "deepseek-v4-flash",
                    "max_tokens": 16000,
                    "messages": [{"role": "user", "content": "Return one action."}],
                }
            )
            codex_request = responses_to_chat(
                {
                    "model": "deepseek-v4-flash",
                    "max_output_tokens": 16000,
                    "input": "Return one action.",
                }
            )
        for request in (claude_request, codex_request):
            self.assertEqual(request["max_tokens"], 4000)
            self.assertFalse(request["enable_thinking"])

    def test_total_task_timeout_is_terminal_not_infrastructure_failure(self):
        class NeverCalledAgent:
            backend_name = "timeout-agent"

            def __init__(self):
                self.calls = 0

            def next_action(self, _state):
                self.calls += 1
                return BirdAction("submit_sql", {"sql": "SELECT 1"}), {}

        task = load_tasks_from_rows([_task(1, "db", False)])[0]
        agent = NeverCalledAgent()
        with patch(
            "tableflow_bench.extraction.bird_interact.runner.time.perf_counter",
            side_effect=[0.0, 2.0, 3.0],
        ):
            record = BirdRunner(
                client=FakeBirdClient(), task_timeout_seconds=1.0
            ).run(task=task, mode="a-interact", agent=agent)
        self.assertEqual(record.error_class, "agent_timeout")
        self.assertEqual(agent.calls, 0)

        wrapped = chat_to_messages(
            {
                "choices": [{"message": {"content": None, "tool_calls": [{"id": "call_submit", "type": "function", "function": {"name": "mcp__bird__submit_sql", "arguments": "{\"sql\":\"SELECT 1\"}"}}]}}],
                "usage": {"prompt_tokens": 7, "completion_tokens": 2},
            },
            model="gpt-5.6-terra",
        )
        self.assertEqual(wrapped["stop_reason"], "tool_use")
        self.assertEqual(wrapped["content"][0]["name"], "mcp__bird__submit_sql")

    def test_claude_messages_bridge_detects_only_a_terminal_mcp_submission(self):
        terminal = [
            {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "call_submit",
                        "content": json.dumps({"ok": True, "terminal_reason": "submitted"}),
                    }
                ],
            }
        ]
        self.assertTrue(_has_terminal_submission(terminal))
        self.assertFalse(_has_terminal_submission([{ "role": "user", "content": "ordinary input" }]))

    def test_claude_messages_bridge_emits_streaming_text_and_tool_events(self):
        response = {
            "id": "msg_test",
            "type": "message",
            "role": "assistant",
            "model": "deepseek-v4-flash",
            "content": [
                {"type": "text", "text": "working"},
                {"type": "tool_use", "id": "tool_1", "name": "read_file", "input": {"path": "TASK.md"}},
            ],
            "stop_reason": "tool_use",
            "stop_sequence": None,
            "usage": {"input_tokens": 5, "output_tokens": 3},
        }

        async def collect() -> str:
            return "".join([chunk async for chunk in _message_events(response)])

        stream = asyncio.run(collect())
        self.assertIn("event: message_start", stream)
        self.assertIn('"type": "text_delta", "text": "working"', stream)
        self.assertIn('"type": "input_json_delta"', stream)
        self.assertIn("event: message_stop", stream)

    def test_codex_responses_bridge_preserves_text_and_usage(self):
        translated = responses_to_chat(
            {
                "model": "deepseek-v4-flash",
                "instructions": "Return one action.",
                "input": [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": "List orders."}]}],
                "max_output_tokens": 64,
            }
        )
        self.assertEqual(translated["messages"][0], {"role": "system", "content": "Return one action."})
        self.assertEqual(translated["messages"][1], {"role": "user", "content": "List orders."})
        response = chat_to_response(
            {"choices": [{"message": {"content": "{\\\"action\\\": \\\"submit_sql\\\"}"}}], "usage": {"prompt_tokens": 5, "completion_tokens": 3}},
            model="deepseek-v4-flash",
        )
        self.assertEqual(response["output"][0]["content"][0]["text"], "{\\\"action\\\": \\\"submit_sql\\\"}")
        self.assertEqual(response["usage"]["input_tokens"], 5)

    def test_codex_responses_bridge_reassembles_chat_sse(self):
        events = [
            {"id": "chat-1", "model": "deepseek-v4-flash", "choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call-1", "type": "function", "function": {"name": "exec", "arguments": '{"command":"dir"'}}]}}]},
            {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": "}"}}]}, "finish_reason": "tool_calls"}]},
        ]
        payload = _chat_payload_from_sse("".join(f"data: {json.dumps(event)}\n" for event in events) + "data: [DONE]\n")
        call = payload["choices"][0]["message"]["tool_calls"][0]
        self.assertEqual("exec", call["function"]["name"])
        self.assertEqual('{"command":"dir"}', call["function"]["arguments"])
        self.assertEqual("tool_calls", payload["choices"][0]["finish_reason"])

    def test_codex_responses_bridge_accepts_single_text_block(self):
        translated = responses_to_chat(
            {
                "model": "gpt-5.6-terra",
                "input": [{"type": "message", "role": "user", "content": {"type": "input_text", "text": "List orders."}}],
            }
        )
        self.assertEqual(translated["messages"], [{"role": "user", "content": "List orders."}])

    def test_codex_model_entry_satisfies_current_catalog_contract(self):
        entry = _codex_model_entry("claude-sonnet-5")
        self.assertEqual(entry["slug"], "claude-sonnet-5")
        self.assertEqual(entry["minimal_client_version"], [0, 147, 0])
        self.assertEqual(entry["shell_type"], "disabled")
        self.assertIn("supports_parallel_tool_calls", entry)
        self.assertEqual(entry["base_instructions"], "")

    def test_codex_model_entry_uses_supported_workspace_shell(self):
        entry = _codex_model_entry("deepseek-v4-flash", enable_workspace_tools=True)
        self.assertEqual(entry["shell_type"], "shell_command")
        self.assertEqual(entry["apply_patch_tool_type"], "freeform")
        self.assertEqual(entry["tool_mode"], "default_tools")

    def test_workspace_tool_budget_counts_only_completed_calls(self):
        from tableflow_bench.extraction.bird_interact.codex_responses_bridge import _workspace_tool_output_count

        self.assertEqual(
            1,
            _workspace_tool_output_count([
                {"type": "function_call", "name": "shell"},
                {"type": "function_call_output", "call_id": "call_1", "output": "ok"},
            ]),
        )

    def test_workspace_tool_budget_ends_with_a_completed_response(self):
        from tableflow_bench.extraction.bird_interact.codex_responses_bridge import _workspace_budget_exhausted_response

        response = _workspace_budget_exhausted_response(
            model="deepseek-v4-flash", completed_calls=48, limit=48
        )
        self.assertEqual("completed", response["status"])
        self.assertEqual("message", response["output"][0]["type"])
        self.assertIn("Stop issuing commands", response["output"][0]["content"][0]["text"])
        self.assertEqual(0, response["usage"]["total_tokens"])

    def test_codex_responses_bridge_accepts_block_text(self):
        response = chat_to_response(
            {
                "choices": [
                    {"message": {"content": [{"type": "text", "text": '{"action":"submit_sql"}'}]}}
                ]
            },
            model="claude-sonnet-5",
        )
        self.assertEqual(response["output"][0]["content"][0]["text"], '{"action":"submit_sql"}')

    def test_codex_responses_bridge_accepts_legacy_function_call(self):
        response = chat_to_response(
            {
                "choices": [
                    {
                        "message": {
                            "content": None,
                            "function_call": {"name": "shell", "arguments": '{"command":"dir"}'},
                        }
                    }
                ]
            },
            model="claude-sonnet-5",
        )
        self.assertEqual(response["output"][0]["type"], "function_call")
        self.assertEqual(response["output"][0]["name"], "shell")

    def test_codex_empty_response_diagnostic_contains_shape_not_content(self):
        shape = _response_shape(
            {
                "choices": [
                    {
                        "finish_reason": "length",
                        "message": {"content": None, "reasoning_content": "private reasoning"},
                    }
                ],
                "usage": {"prompt_tokens": 20, "completion_tokens": 30},
            }
        )
        self.assertEqual(shape["finish_reason"], "length")
        self.assertTrue(shape["has_reasoning_content"])
        self.assertNotIn("private reasoning", json.dumps(shape))

    def test_codex_empty_response_retry_adds_only_protocol_instruction(self):
        original = {"model": "claude-sonnet-5", "messages": [{"role": "user", "content": "task"}]}
        retry = _empty_response_retry_request(original)
        self.assertEqual(retry["messages"][1:], original["messages"])
        self.assertIn("Never return an empty", retry["messages"][0]["content"])
        self.assertEqual(original["messages"][0]["role"], "user")

    def test_codex_responses_bridge_maps_developer_to_system(self):
        translated = responses_to_chat(
            {
                "model": "deepseek-v4-flash",
                "input": [{"type": "message", "role": "developer", "content": "Follow the public contract."}],
            }
        )
        self.assertEqual(translated["messages"], [{"role": "system", "content": "Follow the public contract."}])

    def test_codex_responses_bridge_preserves_builtin_tools_as_functions(self):
        translated = responses_to_chat(
            {
                "model": "deepseek-v4-flash",
                "input": "Return an action.",
                "tools": [{"type": "shell"}],
            }
        )
        self.assertEqual(translated["tools"][0]["function"]["name"], "shell")
        self.assertTrue(translated["tools"][0]["function"]["parameters"]["additionalProperties"])
        self.assertIn("command", translated["tools"][0]["function"]["parameters"]["properties"])

    def test_codex_responses_bridge_maps_custom_exec_to_javascript_schema(self):
        translated = responses_to_chat(
            {
                "model": "deepseek-v4-flash",
                "input": "Inspect the project.",
                "tools": [{"type": "custom", "name": "exec", "format": {"type": "grammar"}}],
            },
            inject_bird_functions=False,
        )
        function = translated["tools"][0]["function"]
        self.assertEqual("exec", function["name"])
        self.assertIn("code", function["parameters"]["properties"])
        self.assertIn("not a shell", function["description"])

    def test_codex_responses_bridge_restores_custom_exec_calls(self):
        response = chat_to_response(
            {
                "choices": [
                    {
                        "message": {
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "call_exec",
                                    "type": "function",
                                    "function": {"name": "exec", "arguments": '{"code":"text(\\"ok\\")"}'},
                                }
                            ],
                        }
                    }
                ]
            },
            model="deepseek-v4-flash",
            custom_tool_names={"exec"},
        )
        item = response["output"][0]
        self.assertEqual("custom_tool_call", item["type"])
        self.assertEqual("exec", item["name"])
        self.assertEqual('text("ok")', item["input"])

    def test_codex_responses_bridge_restores_raw_custom_exec_history(self):
        translated = responses_to_chat(
            {
                "model": "deepseek-v4-flash",
                "input": [
                    {"role": "user", "content": "Inspect the project."},
                    {"type": "custom_tool_call", "id": "call_exec", "call_id": "call_exec", "name": "exec", "input": 'text("ok")'},
                    {"type": "custom_tool_call_output", "call_id": "call_exec", "output": "TASK.md"},
                ],
            },
            inject_bird_functions=False,
        )
        self.assertEqual('{"code": "text(\\"ok\\")"}', translated["messages"][1]["tool_calls"][0]["function"]["arguments"])

    def test_codex_responses_bridge_maps_and_restores_apply_patch(self):
        translated = responses_to_chat(
            {
                "model": "gpt-5.6-terra",
                "input": "Edit the project.",
                "tools": [{"type": "custom", "name": "apply_patch", "format": {"type": "grammar"}}],
            },
            inject_bird_functions=False,
        )
        function = translated["tools"][0]["function"]
        self.assertIn("patch", function["parameters"]["properties"])
        response = chat_to_response(
            {
                "choices": [{"message": {"content": None, "tool_calls": [{
                    "id": "call_patch", "type": "function",
                    "function": {"name": "apply_patch", "arguments": '{"patch":"*** Begin Patch\\n*** End Patch"}'},
                }]}}],
            },
            model="gpt-5.6-terra",
            custom_tool_names={"apply_patch"},
        )
        self.assertEqual("*** Begin Patch\n*** End Patch", response["output"][0]["input"])

    def test_codex_responses_bridge_flattens_native_mcp_namespace_tools(self):
        translated = responses_to_chat(
            {
                "model": "deepseek-v4-flash",
                "input": "Use the available BIRD actions.",
                "tools": [
                    {
                        "type": "namespace",
                        "name": "mcp__bird",
                        "tools": [
                            {
                                "type": "function",
                                "name": "get_schema",
                                "description": "Read task schema.",
                                "parameters": {"type": "object", "properties": {}},
                            }
                        ],
                    }
                ],
            }
        )
        self.assertEqual(translated["tools"][0]["function"]["name"], "get_schema")
        self.assertNotIn("mcp__bird", [tool["function"]["name"] for tool in translated["tools"]])

    def test_codex_responses_bridge_injects_flat_bird_functions_when_namespace_is_omitted(self):
        translated = responses_to_chat(
            {
                "model": "gpt-5.6-terra",
                "input": [
                    {
                        "type": "additional_tools",
                        "tools": [{"type": "namespace", "name": "mcp__bird", "tools": []}],
                    },
                    {"role": "user", "content": "Use the available BIRD actions."},
                ],
            }
        )
        names = {tool["function"]["name"] for tool in translated["tools"]}
        self.assertIn("get_schema", names)
        response = chat_to_response(
            {
                "choices": [
                    {
                        "message": {
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "call_schema",
                                    "type": "function",
                                    "function": {"name": "get_schema", "arguments": "{}"},
                                }
                            ],
                        }
                    }
                ]
            },
            model="gpt-5.6-terra",
        )
        self.assertEqual(response["output"][0]["type"], "function_call")
        self.assertEqual(response["output"][0]["name"], "get_schema")

    def test_codex_native_bridge_qualifies_flat_bird_actions_for_local_mcp(self):
        response = chat_to_response(
            {
                "choices": [
                    {
                        "message": {
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "call_schema",
                                    "type": "function",
                                    "function": {"name": "get_schema", "arguments": "{}"},
                                }
                            ],
                        }
                    }
                ]
            },
            model="deepseek-v4-flash",
            restore_bird_mcp_calls=True,
        )
        item = response["output"][0]
        self.assertEqual(item["type"], "function_call")
        self.assertEqual(item["namespace"], "mcp__bird")
        self.assertEqual(item["name"], "get_schema")

        async def collect_events():
            return [event async for event in _response_events(response)]

        events = asyncio.run(collect_events())
        self.assertTrue(any("response.output_item.added" in event for event in events))

    def test_codex_action_json_bridge_does_not_inject_native_mcp_functions(self):
        translated = responses_to_chat(
            {
                "model": "deepseek-v4-flash",
                "input": "Return exactly one BIRD action as JSON.",
            },
            inject_bird_functions=False,
        )
        self.assertNotIn("tools", translated)

    def test_codex_responses_bridge_ignores_internal_reasoning_items(self):
        translated = responses_to_chat(
            {
                "model": "deepseek-v4-flash",
                "input": [
                    {"type": "reasoning", "summary": []},
                    {"type": "message", "role": "user", "content": "Inspect the public project."},
                ],
            }
        )
        self.assertEqual(translated["messages"], [{"role": "user", "content": "Inspect the public project."}])

    def test_codex_responses_bridge_ignores_additional_tool_metadata(self):
        translated = responses_to_chat(
            {
                "model": "gpt-5.6-terra",
                "input": [
                    {"type": "additional_tools", "role": "developer"},
                    {"type": "message", "role": "user", "content": "Inspect the public project."},
                ],
            }
        )
        self.assertEqual(translated["messages"], [{"role": "user", "content": "Inspect the public project."}])

    def test_codex_usage_removes_cached_tokens_from_input(self):
        usage = _normalize_usage(
            {
                "input_tokens": 100,
                "output_tokens": 7,
                "cached_input_tokens": 80,
            },
            input_includes_cached=True,
        )
        self.assertEqual(usage["input_tokens"], 20)
        self.assertEqual(usage["cached_input_tokens"], 80)

    def test_cli_usage_falls_back_to_claude_code_model_usage(self):
        stdout = json.dumps(
            {
                "result": '{"action":"submit_sql","sql":"SELECT 1"}',
                "usage": {"input_tokens": 0, "output_tokens": 0},
                "modelUsage": {
                    "deepseek-v4-flash": {
                        "inputTokens": 2059,
                        "outputTokens": 28,
                        "cacheReadInputTokens": 7,
                    }
                },
            }
        )
        _, usage, model = _parse_cli_output(stdout)
        self.assertEqual(model, "deepseek-v4-flash")
        self.assertEqual(usage, {"input_tokens": 2059, "output_tokens": 28, "cached_input_tokens": 7})

    def test_native_mcp_actions_are_not_dispatched_twice_by_runner(self):
        task = load_tasks_from_rows([{**_task(1, "db", False), "sol_sql": "SELECT 1"}])[0]
        client = FakeBirdClient()
        record = BirdRunner(client=client).run(
            task=task,
            mode="a-interact",
            agent=NativeSubmitAgent(),
        )
        self.assertTrue(record.phase1_passed)
        self.assertEqual(client.submit_calls, 0)
        self.assertEqual(record.actions[0]["action"], "submit_sql")
        self.assertEqual(record.bird_coins_used, 3.0)

    def test_native_mcp_phase_two_receives_phase_one_evidence(self):
        task = load_tasks_from_rows([{**_task(1, "db", True), "sol_sql": "SELECT 1"}])[0]
        agent = NativeFollowUpCaptureAgent()
        record = BirdRunner(client=FakeBirdClient()).run(task=task, mode="a-interact", agent=agent)
        self.assertTrue(record.phase1_passed)
        self.assertTrue(record.phase2_passed)
        self.assertEqual(agent.phase_two_history[0]["action"], "submit_sql")
        self.assertEqual(agent.phase_two_history[0]["arguments"]["sql"], "SELECT 1")

    def test_native_mcp_event_reader_preserves_actions_and_terminal_reason(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as directory:
            path = Path(directory) / "events.jsonl"
            path.write_text(
                '{"action":"execute_sql","arguments":{"sql":"SELECT 1"},"response":{"success":true}}\n'
                '{"type":"terminal","reason":"budget_exhausted"}\n',
                encoding="utf-8",
            )
            events, reason = _read_mcp_events(path)
        self.assertEqual(events[0]["action"], "execute_sql")
        self.assertEqual(reason, "budget_exhausted")

    def test_native_mcp_server_enforces_allowlist_and_records_official_action(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as directory:
            client = FakeBirdClient()
            server = BirdNativeActionServer(
                task_id="task-1",
                allowed_actions={"get_schema", "submit_sql"},
                client=client,
                event_log=Path(directory) / "events.jsonl",
                budget_remaining=4.0,
            )
            self.assertFalse(server.dispatch("ask_user", {"text": "What does X mean?"})["ok"])
            schema = server.dispatch("get_schema")
            submitted = server.dispatch("submit_sql", {"sql": "SELECT 1"})
            events, reason = _read_mcp_events(Path(directory) / "events.jsonl")

        self.assertTrue(schema["ok"])
        self.assertTrue(submitted["ok"])
        self.assertEqual([row["action"] for row in events], ["get_schema", "submit_sql"])
        self.assertEqual(events[-1]["bird_coin_cost"], 3.0)
        self.assertEqual(reason, "submitted")

    def test_native_mcp_compacts_bulk_evidence_only_for_cli_context(self):
        schema = {
            "schema": (
                'CREATE TABLE "orders" (id integer PRIMARY KEY);\n\n'
                "First 3 rows:\nid\n1\n2\n3\n"
            )
        }
        compact_schema = _agent_context_view("get_schema", schema)
        self.assertIn('CREATE TABLE "orders"', compact_schema["schema"])
        self.assertNotIn("First 3 rows:", compact_schema["schema"])

        knowledge = {
            "knowledge": json.dumps([
                {"knowledge": "Margin", "definition": "long formula"},
                {"knowledge": "Customer", "definition": "long rule"},
            ])
        }
        compact_knowledge = _agent_context_view("get_all_knowledge_definitions", knowledge)
        self.assertEqual(compact_knowledge["knowledge_catalog"], ["Margin", "Customer"])
        self.assertNotIn("long formula", json.dumps(compact_knowledge))

        columns = {
            "column_meanings": json.dumps({"db|orders|amount": "long description"})
        }
        compact_columns = _agent_context_view("get_all_column_meanings", columns)
        self.assertEqual(compact_columns["column_catalog"], ["db|orders|amount"])
        self.assertEqual(_agent_context_view("execute_sql", {"rows": [[1]]}), {"rows": [[1]]})

    def test_native_mcp_audits_raw_schema_while_returning_compact_schema(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        raw_schema = (
            'CREATE TABLE "orders" (id integer PRIMARY KEY);\n\n'
            "First 3 rows:\nid\n1\n2\n3\n"
        )
        with TemporaryDirectory() as directory:
            event_log = Path(directory) / "events.jsonl"
            client = FakeBirdClient()
            client.schema = lambda _task_id: raw_schema
            server = BirdNativeActionServer(
                task_id="task-1",
                allowed_actions={"get_schema"},
                client=client,
                event_log=event_log,
            )
            result = server.dispatch("get_schema")
            events, _ = _read_mcp_events(event_log)

        self.assertNotIn("First 3 rows:", result["result"]["schema"])
        self.assertIn("First 3 rows:", events[0]["response"]["schema"])

    def test_native_mcp_server_stops_before_exceeding_budget(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as directory:
            event_log = Path(directory) / "events.jsonl"
            server = BirdNativeActionServer(
                task_id="task-1",
                allowed_actions={"submit_sql"},
                client=FakeBirdClient(),
                event_log=event_log,
                budget_remaining=2.5,
            )
            result = server.dispatch("submit_sql", {"sql": "SELECT 1"})
            events, reason = _read_mcp_events(event_log)

        self.assertFalse(result["ok"])
        self.assertEqual(events, [])
        self.assertEqual(reason, "budget_exhausted")

    def test_native_mcp_without_events_blocks_the_run(self):
        task = load_tasks_from_rows([{**_task(1, "db", False), "sol_sql": "SELECT 1"}])[0]
        record = BirdRunner(client=FakeBirdClient()).run(
            task=task,
            mode="a-interact",
            agent=NativeNoActionAgent(),
        )
        self.assertEqual(record.error_class, "agent_failure")
        self.assertIn("without action events", record.error)

    def test_native_prompt_requires_focused_clarification_for_undefined_business_rules(self):
        task = load_tasks_from_rows([_task(1, "db", False)])[0]
        prompt = _native_prompt(
            BirdTurnState(
                "c-interact", task, 1, task.amb_user_query, ["ask_user", "submit_sql"]
            )
        )
        self.assertIn("undefined score", prompt)
        self.assertIn("focused question", prompt)

    def test_turn_objective_survives_tool_feedback(self):
        task = load_tasks_from_rows([_task(1, "db", False)])[0]
        state = BirdTurnState(
            "c-interact",
            task,
            1,
            "The previous SQL returned no rows.",
            ["submit_sql"],
            objective="Find the average score for each site.",
        )
        turn = _interactive_turn_from_state(state)
        self.assertEqual(turn.objective, "Find the average score for each site.")
        prompt = _headless_prompt(state)
        self.assertIn("Find the average score for each site.", prompt)
        self.assertIn("The previous SQL returned no rows.", prompt)

    def test_headless_efficiency_guidance_is_opt_in_and_reports_progress(self):
        task = load_tasks_from_rows([_task(1, "db", False)])[0]
        state = BirdTurnState(
            "a-interact",
            task,
            1,
            task.amb_user_query,
            ["get_schema", "submit_sql"],
            history=[
                {"action": "initial_context", "response": {}},
                {"action": "get_schema", "response": {"schema": "CREATE TABLE t(id INT);"}},
            ],
        )
        with patch.dict(
            os.environ,
            {
                "BIRD_HEADLESS_EFFICIENCY_GUIDANCE": "1",
                "BIRD_HEADLESS_ACTION_TARGET": "8",
            },
            clear=False,
        ):
            prompt = _headless_prompt(state)
        self.assertIn("Aim to finish within about 8 decisions", prompt)
        self.assertIn('"decision_turns_used": 1', prompt)
        self.assertIn('"decision_turns_target": 8', prompt)

        final_window = BirdTurnState(
            "a-interact",
            task,
            1,
            task.amb_user_query,
            ["execute_sql", "submit_sql"],
            history=[{"action": "get_schema", "response": {}}] * 6,
        )
        with patch.dict(
            os.environ,
            {
                "BIRD_HEADLESS_EFFICIENCY_GUIDANCE": "1",
                "BIRD_HEADLESS_ACTION_TARGET": "8",
            },
            clear=False,
        ):
            final_prompt = _headless_prompt(final_window)
        self.assertIn("final decision window", final_prompt)

    def test_product_repair_packet_retains_rejected_sql_and_schema_candidates(self):
        task = load_tasks_from_rows([_task(1, "db", False)])[0]
        state = BirdTurnState(
            "c-interact",
            task,
            1,
            "SQL failed Phase 1. Your SQL is not correct.",
            ["submit_sql"],
            history=[
                {
                    "action": "initial_context",
                    "response": {
                        "schema": (
                            "CREATE TABLE core_record (coreregistry INTEGER, "
                            "clientref TEXT, name TEXT);"
                        ),
                        "external_knowledge": "[]",
                    },
                },
                {
                    "action": "submit_sql",
                    "arguments": {"sql": "SELECT c.clientref FROM core_record c"},
                    "response": {"passed": False},
                },
            ],
            objective="Find customer IDs.",
        )
        turn = _interactive_turn_from_state(state)
        agent = object.__new__(InteractiveSQLAgent)
        packet = agent._repair_packet(turn, _Session(messages=[]))
        self.assertEqual(packet["failure_class"], "semantic_contract_gap")
        self.assertIn("clientref", packet["projected_expressions"])
        self.assertIn("coreregistry", packet["identifier_candidates_from_schema"])
        self.assertIn("target_entity_and_grain", packet["unresolved_objective_slots"])

    def test_pre_submit_linter_rejects_wrong_alias_column_without_guessing_repair(self):
        turn = InteractiveExtractionTurn(
            task_id="generic-task",
            mode="c-interact",
            phase=1,
            objective="List customer IDs.",
            feedback="",
            allowed_actions=("submit_sql",),
            action_descriptions={},
            initial_context={
                "schema": "CREATE TABLE accounts (account_id INTEGER, name TEXT);"
            },
        )
        issues = InteractiveSQLAgent._static_submission_issues(
            {
                "action": "submit_sql",
                "arguments": {"sql": "SELECT a.customer_id FROM accounts a"},
            },
            turn,
        )
        self.assertEqual(
            issues,
            ["column a.customer_id is not present in the public schema for that alias"],
        )

    def test_semantic_contract_flags_only_explicit_sql_omissions(self):
        agent = object.__new__(InteractiveSQLAgent)
        agent.semantic_contract = SemanticContractPolicy(enabled=True)
        turn = InteractiveExtractionTurn(
            task_id="generic-task",
            mode="interactive",
            phase=1,
            objective=(
                "Show the top 10 accounts, display their rank, and count the number of "
                "different countries for each account."
            ),
            feedback="",
            allowed_actions=("submit_sql",),
            action_descriptions={},
            initial_context={"external_knowledge": "[]"},
        )
        contract = agent._build_semantic_contract(turn)
        issues = InteractiveSQLAgent._semantic_submission_issues(
            {
                "action": "submit_sql",
                "arguments": {"sql": "SELECT account_id, COUNT(country) FROM logins GROUP BY account_id"},
            },
            contract,
        )
        self.assertEqual(len(issues), 3)
        self.assertTrue(any("ranking" in issue.lower() for issue in issues))
        self.assertTrue(any("limit 10" in issue.lower() for issue in issues))
        self.assertTrue(any("count(distinct" in issue.lower() for issue in issues))

    def test_semantic_contract_treats_ranked_order_as_order_not_projection(self):
        agent = object.__new__(InteractiveSQLAgent)
        agent.semantic_contract = SemanticContractPolicy(enabled=True)
        turn = InteractiveExtractionTurn(
            task_id="generic-task",
            mode="interactive",
            phase=1,
            objective="Show each site and its average score, ranked from highest to lowest.",
            feedback="",
            allowed_actions=("submit_sql",),
            action_descriptions={},
            initial_context={"external_knowledge": "[]"},
        )
        contract = agent._build_semantic_contract(turn)
        self.assertEqual(
            [check["kind"] for check in contract["deterministic_checks"]],
            ["order_by"],
        )
        issues = InteractiveSQLAgent._semantic_submission_issues(
            {
                "action": "submit_sql",
                "arguments": {
                    "sql": "SELECT site_id, AVG(score) FROM scans GROUP BY site_id ORDER BY AVG(score) DESC"
                },
            },
            contract,
        )
        self.assertEqual(issues, [])

    def test_semantic_contract_keeps_oneshot_default_disabled(self):
        self.assertFalse(SemanticContractPolicy().enabled)
        self.assertFalse(
            SemanticContractPolicy().prefer_public_evidence_on_rejection
        )
        self.assertFalse(
            SemanticContractPolicy().enforce_relationship_output_contract
        )
        self.assertFalse(ExternalFeedbackRepairPolicy().enabled)

    def test_public_evidence_route_skips_an_extra_repair_planning_call(self):
        agent = object.__new__(InteractiveSQLAgent)
        agent.semantic_contract = SemanticContractPolicy(
            enabled=True, prefer_public_evidence_on_rejection=True
        )
        turn = InteractiveExtractionTurn(
            task_id="generic-task",
            mode="c-interact",
            phase=1,
            objective="Rank accounts by the requested risk score.",
            feedback="The submitted SQL was not accepted.",
            allowed_actions=("ask_user", "submit_sql"),
            action_descriptions={},
        )
        route = agent._public_evidence_repair_plan(
            turn,
            {
                "failure_class": "semantic_contract_gap",
                "evidence_ledger": {
                    "slots": [
                        {
                            "name": "business_metric_definition",
                            "status": "public_evidence_available",
                            "evidence": ["Risk score is defined as balance / limit."],
                        }
                    ]
                },
            },
        )
        self.assertEqual(route["recommended_action"], "submit_sql")
        self.assertEqual(route["repair_target_slot"], "business_metric_definition")

    def test_formula_ledger_matches_only_a_named_public_metric(self):
        schema = (
            "CREATE TABLE vendors (vendsucccount INT, vendtxcount INT, "
            "venddisputecount INT, vendrate NUMERIC, unrelated INT);"
        )
        knowledge = [
            json.dumps(
                {
                    "knowledge": "Vendor Trust Index (VTI)",
                    "definition": (
                        "VTI = vendsucccount / vendtxcount * 100 - "
                        "venddisputecount / vendtxcount * 50 + vendrate * 5"
                    ),
                }
            ),
            json.dumps(
                {
                    "knowledge": "Unrelated Risk Score",
                    "definition": "Unrelated Risk Score = unrelated * 5",
                }
            ),
        ]
        ledger = InteractiveSQLAgent._build_evidence_ledger(
            [{"name": "business_metric_definition"}],
            knowledge,
            evidence_text="Show the Vendor Trust Index for vendors.",
            schema=schema,
        )
        requirements = ledger["formula_requirements"]
        self.assertEqual(len(requirements), 1)
        self.assertEqual(requirements[0]["name"], "Vendor Trust Index (VTI)")
        self.assertEqual(
            requirements[0]["required_identifiers"],
            ["venddisputecount", "vendrate", "vendsucccount", "vendtxcount"],
        )

    def test_formula_provenance_gate_flags_missing_formula_column(self):
        contract = {
            "deterministic_checks": [],
            "evidence_ledger": {
                "formula_requirements": [
                    {
                        "name": "Vendor Trust Index (VTI)",
                        "required_identifiers": ["vendsucccount", "vendtxcount"],
                    }
                ]
            },
        }
        issues = InteractiveSQLAgent._semantic_submission_issues(
            {
                "action": "submit_sql",
                "arguments": {"sql": "SELECT vendsucccount FROM vendors"},
            },
            contract,
        )
        self.assertEqual(len(issues), 1)
        self.assertIn("vendtxcount", issues[0])

    def test_formula_provenance_gate_requires_explicit_metric_abbreviation(self):
        contract = {
            "deterministic_checks": [],
            "evidence_ledger": {
                "formula_requirements": [
                    {
                        "name": "Vendor Trust Index (VTI)",
                        "required_identifiers": ["vendsucccount", "vendtxcount"],
                        "canonical_alias": "vti",
                    }
                ]
            },
        }
        issues = InteractiveSQLAgent._semantic_submission_issues(
            {
                "action": "submit_sql",
                "arguments": {
                    "sql": (
                        "SELECT vendsucccount / vendtxcount AS vendor_trust_index "
                        "FROM vendors"
                    )
                },
            },
            contract,
        )
        self.assertEqual(len(issues), 1)
        self.assertIn("canonical output label vti", issues[0])

    def test_schema_catalog_survives_gateway_samples_after_ddl(self):
        schema = (
            'CREATE TABLE "vendors" (vendregistry TEXT, vendtxcount INT);\n\n'
            'First 3 rows:\nvendregistry vendtxcount\nV1 10\n\n'
            'CREATE TABLE "markets" (mktregistry TEXT);'
        )
        catalog = InteractiveSQLAgent._schema_catalog(schema)
        self.assertEqual(catalog["vendors"], {"vendregistry", "vendtxcount"})
        self.assertEqual(catalog["markets"], {"mktregistry"})

    def test_relationship_output_guard_rejects_reference_key_for_requested_entity(self):
        schema = (
            "CREATE TABLE vendors (vendregistry TEXT, mktref TEXT);"
            "CREATE TABLE markets (mktregistry TEXT, mktdenom TEXT);"
        )
        requirements = InteractiveSQLAgent._relationship_output_requirements(
            schema, "Show the associated market for each vendor."
        )
        self.assertEqual(requirements[0]["entity_table"], "markets")
        contract = {"relationship_output_requirements": requirements}
        issues = InteractiveSQLAgent._semantic_submission_issues(
            {
                "action": "submit_sql",
                "arguments": {"sql": "SELECT vendregistry, mktref FROM vendors"},
            },
            contract,
        )
        self.assertEqual(len(issues), 1)
        self.assertIn("without joining markets", issues[0])

    def test_relationship_output_guard_canonicalizes_expanded_entity_alias(self):
        contract = {
            "relationship_output_requirements": [
                {
                    "entity_table": "markets",
                    "canonical_alias": "market",
                    "foreign_columns": ["mktref"],
                }
            ]
        }
        issues = InteractiveSQLAgent._semantic_submission_issues(
            {
                "action": "submit_sql",
                "arguments": {
                    "sql": (
                        "SELECT v.vendregistry, m.mktdenom AS market_name "
                        "FROM vendors v JOIN markets m ON v.mktref = m.mktregistry"
                    )
                },
            },
            contract,
        )
        self.assertEqual(len(issues), 1)
        self.assertIn("Alias its descriptive output as market", issues[0])

    def test_knowledge_retrieval_expands_to_public_parent_definition(self):
        knowledge = json.dumps(
            [
                {
                    "id": 11,
                    "knowledge": "Vendor Trust Index (VTI)",
                    "definition": "VTI = successful transactions / all transactions",
                    "children_knowledge": -1,
                },
                {
                    "id": 21,
                    "knowledge": "Trusted Vendor",
                    "definition": "A vendor with VTI > 80 and Advanced verification.",
                    "children_knowledge": [11],
                },
                {
                    "id": 77,
                    "knowledge": "Unrelated Metric",
                    "definition": "Unrelated Metric = 1",
                    "children_knowledge": -1,
                },
            ]
        )
        evidence = InteractiveSQLAgent._relevant_knowledge_evidence(
            "Identify trustworthy vendors and show their Vendor Trust Index.",
            knowledge,
            limit=4,
        )
        names = {json.loads(item)["knowledge"] for item in evidence}
        self.assertIn("Vendor Trust Index (VTI)", names)
        self.assertIn("Trusted Vendor", names)
        self.assertNotIn("Unrelated Metric", names)

    def test_knowledge_retrieval_prioritizes_metric_title_over_incidental_prose(self):
        knowledge = json.dumps(
            [
                {
                    "id": 7,
                    "knowledge": "vendor_verification_level",
                    "description": "Vendors with trust and index terminology in prose.",
                    "definition": "A descriptive record only.",
                    "children_knowledge": -1,
                },
                {
                    "id": 11,
                    "knowledge": "Vendor Trust Index (VTI)",
                    "description": "Measures vendor reliability.",
                    "definition": "VTI = successful / total.",
                    "children_knowledge": -1,
                },
            ]
        )
        evidence = InteractiveSQLAgent._relevant_knowledge_evidence(
            "Show Vendor Trust Index for vendors.", knowledge, limit=1
        )
        self.assertEqual(json.loads(evidence[0])["knowledge"], "Vendor Trust Index (VTI)")

    def test_evidence_ledger_promotes_metric_parent_to_business_rule(self):
        schema = (
            "CREATE TABLE vendors (vendsucccount INT, vendtxcount INT, "
            "vendchecklvl TEXT);"
        )
        knowledge = [
            json.dumps(
                {
                    "id": 11,
                    "knowledge": "Vendor Trust Index (VTI)",
                    "definition": "VTI = vendsucccount / vendtxcount",
                    "type": "calculation_knowledge",
                    "children_knowledge": -1,
                }
            ),
            json.dumps(
                {
                    "id": 21,
                    "knowledge": "Trusted Vendor",
                    "definition": "A vendor with VTI > 80 and Advanced verification.",
                    "type": "domain_knowledge",
                    "children_knowledge": [11],
                }
            ),
        ]
        ledger = InteractiveSQLAgent._build_evidence_ledger(
            [{"name": "business_metric_definition"}],
            knowledge,
            evidence_text="Find trustworthy vendors and show Vendor Trust Index.",
            schema=schema,
        )
        self.assertEqual(
            ledger["grounded_business_rules"],
            [
                {
                    "name": "Trusted Vendor",
                    "definition": "A vendor with VTI > 80 and Advanced verification.",
                }
            ],
        )

    def test_ambiguous_class_policy_asks_one_complete_definition_question(self):
        agent = object.__new__(InteractiveSQLAgent)
        agent.semantic_contract = SemanticContractPolicy(
            enabled=True, ask_complete_definition_for_ambiguous_class=True
        )
        turn = InteractiveExtractionTurn(
            task_id="generic-task",
            mode="c-interact",
            phase=1,
            objective="Find the biggest suspicious accounts.",
            feedback="",
            allowed_actions=("ask_user", "submit_sql"),
            action_descriptions={},
            clarification_remaining=1,
            history=({"action": "initial_context", "response": {}},),
        )
        question = agent._initial_definition_question(
            turn,
            _Session(messages=[], semantic_contract={"evidence_ledger": {}}),
        )
        self.assertIn("complete business definition", question)
        self.assertIn(turn.objective, question)

    def test_ambiguous_class_policy_respects_public_rule_and_user_answer(self):
        agent = object.__new__(InteractiveSQLAgent)
        agent.semantic_contract = SemanticContractPolicy(
            enabled=True, ask_complete_definition_for_ambiguous_class=True
        )
        turn = InteractiveExtractionTurn(
            task_id="generic-task",
            mode="c-interact",
            phase=1,
            objective="Find high risk accounts.",
            feedback="",
            allowed_actions=("ask_user", "submit_sql"),
            action_descriptions={},
            clarification_remaining=1,
            history=({"action": "ask_user", "response": {"answer": "Use the documented rule."}},),
        )
        self.assertEqual(
            agent._initial_definition_question(
                turn,
                _Session(
                    messages=[],
                    semantic_contract={"evidence_ledger": {"grounded_business_rules": [{"name": "Risk Account"}]}},
                ),
            ),
            "",
        )

    def test_native_prompt_does_not_force_a_clarification_action(self):
        task = load_tasks_from_rows([_task(1, "db", False)])[0]
        state = BirdTurnState(
            task=task,
            mode="c-interact",
            phase=1,
            objective="Rank sites by an Observability Index (AOI).",
            message="Rank sites by an Observability Index (AOI).",
            allowed_actions=["ask_user", "submit_sql"],
        )
        prompt = _native_prompt(state)
        self.assertNotIn("MANDATORY FIRST ACTION", prompt)
        self.assertIn("ask one focused question", prompt)

    def test_phase_two_prompt_keeps_accepted_sql_when_enabled(self):
        agent = object.__new__(InteractiveSQLAgent)
        agent.semantic_contract = SemanticContractPolicy(
            enabled=True, preserve_accepted_phase=True
        )
        turn = InteractiveExtractionTurn(
            task_id="generic-task",
            mode="interactive",
            phase=2,
            objective="Also include the latest risk score.",
            feedback="",
            allowed_actions=("submit_sql",),
            action_descriptions={},
            history=(
                {
                    "action": "submit_sql",
                    "arguments": {"sql": "SELECT account_id FROM accounts"},
                    "response": {"passed": True},
                },
            ),
        )
        payload = json.loads(agent._initial_prompt(turn, {"required_slots": []}).split("\n", 1)[1])
        self.assertEqual(payload["accepted_previous_phase_sql"], "SELECT account_id FROM accounts")

    def test_query_spec_phase_delta_preserves_only_explicitly_additive_follow_up(self):
        history = (
            {
                "action": "submit_sql",
                "arguments": {
                    "sql": (
                        "SELECT account_id AS customer_id, balance AS current_balance "
                        "FROM accounts"
                    )
                },
                "response": {"passed": True},
            },
        )
        ledger = InteractiveSQLAgent._accepted_query_ledger(history)
        self.assertEqual(ledger["output_names"], ["customer_id", "current_balance"])
        self.assertTrue(
            InteractiveSQLAgent._follow_up_requests_preservation(
                "Also show each customer's risk level."
            )
        )
        self.assertFalse(
            InteractiveSQLAgent._follow_up_requests_preservation(
                "Instead, show the total number of customers."
            )
        )

    def test_phase_delta_gate_detects_dropped_accepted_output(self):
        spec = {
            "phase_delta": {
                "preserve_accepted_projection": True,
                "accepted_output_names": ["customer_id", "current_balance"],
            }
        }
        issues = InteractiveSQLAgent._phase_delta_submission_issues(
            {
                "action": "submit_sql",
                "arguments": {"sql": "SELECT customer_id, risk_level FROM accounts"},
            },
            spec,
        )
        self.assertEqual(len(issues), 1)
        self.assertIn("current_balance", issues[0])

    def test_query_spec_clarification_is_one_time_and_public_action_only(self):
        agent = object.__new__(InteractiveSQLAgent)
        agent.semantic_contract = SemanticContractPolicy(query_spec_planning=True)
        session = _Session(
            messages=[],
            query_spec={"clarification_question": "Which eligibility rule should apply?"},
        )
        turn = InteractiveExtractionTurn(
            task_id="generic-task",
            mode="interactive",
            phase=1,
            objective="Find eligible accounts.",
            feedback="",
            allowed_actions=("ask_user", "submit_sql"),
            action_descriptions={},
            clarification_remaining=1,
            history=({"action": "initial_context", "response": {}},),
        )
        question = agent._query_spec_clarification_question(turn, session)
        self.assertIn("complete business definition", question)
        self.assertIn(turn.objective, question)
        answered_turn = InteractiveExtractionTurn(
            **{**turn.__dict__, "history": ({"action": "ask_user", "response": {"answer": "Use the documented rule."}},)}
        )
        self.assertEqual(agent._query_spec_clarification_question(answered_turn, session), "")

    def test_query_spec_does_not_turn_ordered_rank_wording_into_output(self):
        spec = InteractiveSQLAgent._validate_grounded_query_spec(
            {
                "entity_grain": "one row per site",
                "required_outputs": ["site code", "site name", "average score", "rank"],
                "derived_rules": [],
                "aggregation_and_time": [],
                "ordering_and_limit": ["descending by score"],
            },
            {},
            objective="Show site code and name, ranked from highest to lowest quality.",
        )
        self.assertNotIn("rank", spec["required_outputs"])

    def test_action_decision_retries_one_invalid_model_shape(self):
        agent = object.__new__(InteractiveSQLAgent)
        responses = iter(
            [
                ({"reasoning": "not an action"}, {"input_tokens": 2, "output_tokens": 1, "cached_input_tokens": 0}),
                ({"action": "submit_sql", "arguments": {"sql": "SELECT 1"}}, {"input_tokens": 3, "output_tokens": 2, "cached_input_tokens": 0}),
            ]
        )
        turn = InteractiveExtractionTurn(
            task_id="generic-task",
            mode="interactive",
            phase=1,
            objective="Return one value.",
            feedback="",
            allowed_actions=("submit_sql",),
            action_descriptions={},
        )
        with _mock_model_replies(agent, responses):
            decision, usage = agent._request_decision([], turn)
        self.assertEqual(decision["action"], "submit_sql")
        self.assertEqual(usage["input_tokens"], 5)

    def test_action_decision_retries_empty_ask_user_text(self):
        agent = object.__new__(InteractiveSQLAgent)
        responses = iter(
            [
                ({"action": "ask_user", "arguments": {}}, {"input_tokens": 2, "output_tokens": 1, "cached_input_tokens": 0}),
                ({"action": "ask_user", "arguments": {"text": "Which reporting period should I use?"}}, {"input_tokens": 3, "output_tokens": 2, "cached_input_tokens": 0}),
            ]
        )
        turn = InteractiveExtractionTurn(
            task_id="generic-task",
            mode="interactive",
            phase=1,
            objective="Return one value.",
            feedback="",
            allowed_actions=("ask_user", "submit_sql"),
            action_descriptions={},
        )
        with _mock_model_replies(agent, responses):
            decision, usage = agent._request_decision([], turn)
        self.assertEqual(decision["action"], "ask_user")
        self.assertEqual(decision["arguments"]["text"], "Which reporting period should I use?")
        self.assertEqual(usage["input_tokens"], 5)

    def test_interactive_agent_retries_transient_gateway_error(self):
        from unittest.mock import Mock, patch

        agent = object.__new__(InteractiveSQLAgent)
        agent.api_base = "http://gateway/v1"
        agent.api_key = "test-key"
        agent.model = "test-model"
        agent.timeout_seconds = 1.0
        temporary = Mock(status_code=502, text="temporary upstream failure")
        success = Mock(status_code=200, text="")
        success.json.return_value = {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {"action": "submit_sql", "arguments": {"sql": "SELECT 1"}}
                        )
                    }
                }
            ],
            "usage": {"prompt_tokens": 4, "completion_tokens": 2},
        }
        with (
            patch(
                "tableflow.extraction.agents.interactive_sql_agent.requests.post",
                side_effect=[temporary, success],
            ) as post,
            patch("tableflow.extraction.agents.interactive_sql_agent.time.sleep") as sleep,
        ):
            payload, usage = agent._request_json([], max_tokens=50)
        self.assertEqual(payload["action"], "submit_sql")
        self.assertEqual(usage["input_tokens"], 4)
        self.assertEqual(post.call_count, 2)
        sleep.assert_called_once_with(0.5)

    def test_interactive_agent_retries_gateway_route_error_misreported_as_400(self):
        from unittest.mock import Mock, patch

        agent = object.__new__(InteractiveSQLAgent)
        agent.api_base = "http://gateway/v1"
        agent.api_key = "test-key"
        agent.model = "test-model"
        agent.timeout_seconds = 1.0
        temporary = Mock(
            status_code=400,
            text='{"error":{"message":"unknown provider for model test-model",'
            '"type":"upstream_error"}}',
        )
        success = Mock(status_code=200, text="")
        success.json.return_value = {
            "choices": [{"message": {"content": '{"action":"get_schema","arguments":{}}'}}],
            "usage": {"prompt_tokens": 4, "completion_tokens": 2},
        }
        with (
            patch(
                "tableflow.extraction.agents.interactive_sql_agent.requests.post",
                side_effect=[temporary, success],
            ) as post,
            patch("tableflow.extraction.agents.interactive_sql_agent.time.sleep") as sleep,
        ):
            payload, _ = agent._request_json([], max_tokens=50)
        self.assertEqual(payload["action"], "get_schema")
        self.assertEqual(post.call_count, 2)
        sleep.assert_called_once_with(0.5)

    def test_interactive_agent_waits_longer_for_explicit_gateway_cpu_overload(self):
        from unittest.mock import Mock, patch

        agent = object.__new__(InteractiveSQLAgent)
        agent.api_base = "http://gateway/v1"
        agent.api_key = "test-key"
        agent.model = "test-model"
        agent.timeout_seconds = 1.0
        overloaded = Mock(
            status_code=503,
            text='{"error":{"message":"system cpu overloaded"}}',
        )
        success = Mock(status_code=200, text="")
        success.json.return_value = {
            "choices": [{"message": {"content": '{"action":"get_schema","arguments":{}}'}}],
            "usage": {"prompt_tokens": 4, "completion_tokens": 2},
        }
        with (
            patch(
                "tableflow.extraction.agents.interactive_sql_agent.requests.post",
                side_effect=[overloaded, success],
            ) as post,
            patch("tableflow.extraction.agents.interactive_sql_agent.time.sleep") as sleep,
        ):
            payload, _ = agent._request_json([], max_tokens=50)
        self.assertEqual(payload["action"], "get_schema")
        self.assertEqual(post.call_count, 2)
        sleep.assert_called_once_with(5.0)

    def test_interactive_agent_does_not_replay_non_json_reply_with_unknown_usage(self):
        from unittest.mock import Mock, patch

        agent = object.__new__(InteractiveSQLAgent)
        agent.api_base = "http://gateway/v1"
        agent.api_key = "test-key"
        agent.model = "test-model"
        agent.timeout_seconds = 1.0
        agent.disable_reasoning = False
        agent.structured_output_mode = "json_object"
        non_json = Mock(status_code=200, text="")
        non_json.json.side_effect = ValueError("Expecting value")
        success = Mock(status_code=200, text="")
        success.json.return_value = {
            "choices": [{"message": {"content": '{"action":"get_schema","arguments":{}}'}}],
            "usage": {"prompt_tokens": 4, "completion_tokens": 2},
        }
        with (
            patch(
                "tableflow.extraction.agents.interactive_sql_agent.requests.post",
                side_effect=[non_json, success],
            ) as post,
            patch("tableflow.extraction.agents.interactive_sql_agent.time.sleep") as sleep,
        ):
            with self.assertRaisesRegex(RuntimeError, 'usage may be unknown'):
                agent._request_json([], max_tokens=50)
        self.assertEqual(post.call_count, 1)
        sleep.assert_not_called()

    def test_interactive_agent_can_disable_reasoning_for_structured_actions(self):
        from unittest.mock import Mock, patch

        agent = object.__new__(InteractiveSQLAgent)
        agent.api_base = "http://gateway/v1"
        agent.api_key = "test-key"
        agent.model = "test-model"
        agent.timeout_seconds = 1.0
        agent.disable_reasoning = True
        success = Mock(status_code=200, text="")
        success.json.return_value = {
            "choices": [{"message": {"content": '{"action":"get_schema","arguments":{}}'}}],
            "usage": {"prompt_tokens": 4, "completion_tokens": 2},
        }
        with patch(
            "tableflow.extraction.agents.interactive_sql_agent.requests.post",
            return_value=success,
        ) as post:
            agent._request_json([], max_tokens=50)
        self.assertFalse(post.call_args.kwargs["json"].get("enable_thinking"))

    def test_interactive_agent_json_mode_includes_explicit_instruction(self):
        from unittest.mock import Mock, patch

        agent = object.__new__(InteractiveSQLAgent)
        agent.api_base = "http://gateway/v1"
        agent.api_key = "test-key"
        agent.model = "test-model"
        agent.timeout_seconds = 1.0
        success = Mock(status_code=200, text="")
        success.json.return_value = {
            "choices": [{"message": {"content": '{"action":"get_schema","arguments":{}}'}}],
            "usage": {"prompt_tokens": 4, "completion_tokens": 2},
        }
        with patch(
            "tableflow.extraction.agents.interactive_sql_agent.requests.post",
            return_value=success,
        ) as post:
            agent._request_json(
                [{"role": "user", "content": "Choose the next action."}],
                max_tokens=50,
            )
        messages = post.call_args.kwargs["json"]["messages"]
        self.assertTrue(
            any("json" in str(message.get("content") or "").lower() for message in messages)
        )

    def test_interactive_agent_prompt_mode_keeps_json_contract_without_response_format(self):
        from unittest.mock import Mock, patch

        agent = object.__new__(InteractiveSQLAgent)
        agent.api_base = "http://gateway/v1"
        agent.api_key = "test-key"
        agent.model = "test-model"
        agent.timeout_seconds = 1.0
        agent.disable_reasoning = False
        agent.structured_output_mode = "prompt"
        success = Mock(status_code=200, text="")
        success.json.return_value = {
            "choices": [{"message": {"content": '{"action":"get_schema","arguments":{}}'}}],
            "usage": {"prompt_tokens": 4, "completion_tokens": 2},
        }
        with patch(
            "tableflow.extraction.agents.interactive_sql_agent.requests.post",
            return_value=success,
        ) as post:
            agent._request_json(
                [{"role": "user", "content": "Choose the next action."}],
                max_tokens=50,
            )
        request = post.call_args.kwargs["json"]
        self.assertNotIn("response_format", request)
        self.assertIn("json", request["messages"][0]["content"].lower())
        self.assertFalse(request["stream"])

    def test_interactive_agent_json_mode_injects_lowercase_json_each_turn(self):
        from unittest.mock import Mock, patch

        agent = object.__new__(InteractiveSQLAgent)
        agent.api_base = "http://gateway/v1"
        agent.api_key = "test-key"
        agent.model = "test-model"
        agent.timeout_seconds = 1.0
        agent.disable_reasoning = False
        agent.structured_output_mode = "json_object"
        success = Mock(status_code=200, text="")
        success.json.return_value = {
            "choices": [{"message": {"content": '{"action":"get_schema","arguments":{}}'}}],
            "usage": {"prompt_tokens": 4, "completion_tokens": 2},
        }
        with patch(
            "tableflow.extraction.agents.interactive_sql_agent.requests.post",
            return_value=success,
        ) as post:
            agent._request_json(
                [{"role": "user", "content": "Return JSON for the next action."}],
                max_tokens=50,
            )
        request = post.call_args.kwargs["json"]
        self.assertEqual(request["messages"][-1]["content"], "Return exactly one valid json object.")

    def test_repair_packet_classifies_postgres_type_errors(self):
        turn = InteractiveExtractionTurn(
            task_id="generic-task",
            mode="c-interact",
            phase=1,
            objective="Round the score.",
            feedback="",
            allowed_actions=("submit_sql",),
            action_descriptions={},
            initial_context={"schema": "CREATE TABLE scores (score DOUBLE PRECISION);"},
            history=(
                {
                    "action": "submit_sql",
                    "arguments": {"sql": "SELECT ROUND(score, 2) FROM scores"},
                    "response": {
                        "passed": False,
                        "message": "function round(double precision, integer) does not exist",
                    },
                },
            ),
        )
        packet = object.__new__(InteractiveSQLAgent)._repair_packet(
            turn, _Session(messages=[])
        )
        self.assertEqual(packet["failure_class"], "execution_type")

    def test_external_feedback_repair_plan_requires_a_changed_assumption(self):
        turn = InteractiveExtractionTurn(
            task_id="generic-task",
            mode="interactive",
            phase=1,
            objective="Find customer IDs with the requested payment rule.",
            feedback="The submitted SQL was not accepted.",
            allowed_actions=("ask_user", "submit_sql"),
            action_descriptions={},
        )
        packet = {"failure_class": "semantic_contract_gap"}
        with self.assertRaisesRegex(ValueError, "changed_assumption"):
            InteractiveSQLAgent._validate_external_repair_plan(
                {
                    "recommended_action": "ask_user",
                    "clarification_question": "Which payment rule should apply?",
                },
                turn,
                packet,
                must_clarify=True,
            )

    def test_external_feedback_repair_plan_forces_focused_question_when_configured(self):
        turn = InteractiveExtractionTurn(
            task_id="generic-task",
            mode="interactive",
            phase=1,
            objective="Find customers meeting the requested score.",
            feedback="The submitted SQL was not accepted.",
            allowed_actions=("ask_user", "submit_sql"),
            action_descriptions={},
        )
        plan = InteractiveSQLAgent._validate_external_repair_plan(
            {
                "changed_assumption": "The score threshold cannot be inferred from the public context.",
                "evidence_used": ["objective", "runtime_feedback"],
                "recommended_action": "ask_user",
                "clarification_question": "Which score threshold should I use?",
            },
            turn,
            {"failure_class": "semantic_contract_gap"},
            must_clarify=True,
        )
        self.assertEqual(plan["recommended_action"], "ask_user")
        self.assertEqual(
            ExternalFeedbackRepairPolicy().enabled,
            False,
        )

    def test_contract_repair_question_targets_one_public_slot(self):
        turn = InteractiveExtractionTurn(
            task_id="generic-task",
            mode="interactive",
            phase=1,
            objective="Rank accounts by the requested risk score.",
            feedback="The submitted SQL was not accepted.",
            allowed_actions=("ask_user", "submit_sql"),
            action_descriptions={},
        )
        packet = {
            "failure_class": "semantic_contract_gap",
            "semantic_contract": {
                "required_slots": [
                    {"name": "business_metric_definition", "source": "objective"},
                    {"name": "ranking_or_limit", "source": "objective"},
                ]
            },
        }
        with self.assertRaisesRegex(ValueError, "semantic-contract slot"):
            InteractiveSQLAgent._validate_external_repair_plan(
                {
                    "changed_assumption": "The risk score formula was not grounded.",
                    "recommended_action": "ask_user",
                    "clarification_question": "Which risk score formula should apply?",
                },
                turn,
                packet,
                must_clarify=True,
                require_target_slot=True,
            )
        plan = InteractiveSQLAgent._validate_external_repair_plan(
            {
                "changed_assumption": "The risk score formula was not grounded.",
                "recommended_action": "ask_user",
                "clarification_question": "Should risk score use the documented balance-to-limit ratio?",
                "repair_target_slot": "business_metric_definition",
            },
            turn,
            packet,
            must_clarify=True,
            require_target_slot=True,
        )
        self.assertEqual(plan["repair_target_slot"], "business_metric_definition")

    def test_external_feedback_repair_plan_directly_fixes_execution_errors(self):
        turn = InteractiveExtractionTurn(
            task_id="generic-task",
            mode="interactive",
            phase=1,
            objective="List account IDs.",
            feedback="column a.customer_id does not exist",
            allowed_actions=("ask_user", "submit_sql"),
            action_descriptions={},
        )
        with self.assertRaisesRegex(ValueError, "directly fix"):
            InteractiveSQLAgent._validate_external_repair_plan(
                {
                    "changed_assumption": "The column belongs to another table.",
                    "recommended_action": "ask_user",
                    "clarification_question": "Which account ID should I use?",
                },
                turn,
                {"failure_class": "execution_binding"},
                must_clarify=False,
                must_submit=True,
            )

    def test_external_feedback_repair_retries_an_invalid_plan_once(self):
        agent = object.__new__(InteractiveSQLAgent)
        agent.external_feedback_repair = ExternalFeedbackRepairPolicy(
            enabled=True,
            require_direct_fix_for_execution_errors=True,
        )
        responses = iter(
            [
                {
                    "changed_assumption": "The column belongs to another table.",
                    "recommended_action": "ask_user",
                    "clarification_question": "Which ID should I use?",
                },
                {
                    "changed_assumption": "The column belongs to another table.",
                    "recommended_action": "submit_sql",
                    "clarification_question": "",
                },
            ]
        )
        turn = InteractiveExtractionTurn(
            task_id="generic-task",
            mode="interactive",
            phase=1,
            objective="List account IDs.",
            feedback="column a.customer_id does not exist",
            allowed_actions=("ask_user", "submit_sql"),
            action_descriptions={},
        )
        with _mock_model_replies(agent, ((payload, {'input_tokens': 1, 'output_tokens': 1}) for payload in responses)):
            plan, usage = agent._request_external_repair_plan(
                [], turn, {"failure_class": "execution_binding"}
            )
        self.assertEqual(plan["recommended_action"], "submit_sql")
        self.assertEqual(usage["input_tokens"], 2)

    def test_external_feedback_repair_falls_back_after_two_invalid_plans(self):
        agent = object.__new__(InteractiveSQLAgent)
        agent.external_feedback_repair = ExternalFeedbackRepairPolicy(
            enabled=True,
            require_clarification_for_generic_rejection=True,
        )
        responses = iter(
            [
                {
                    "changed_assumption": "The join might be wrong.",
                    "recommended_action": "ask_user",
                    "clarification_question": "Which table should I join?",
                },
                {
                    "changed_assumption": "The column might be wrong.",
                    "recommended_action": "ask_user",
                    "clarification_question": "Which column should I use?",
                },
            ]
        )
        turn = InteractiveExtractionTurn(
            task_id="generic-task",
            mode="c-interact",
            phase=1,
            objective="List significant transactions.",
            feedback="SQL was rejected.",
            allowed_actions=("ask_user", "submit_sql"),
            action_descriptions={},
            history=(
                {"action": "ask_user", "response": {"answer": "Use the documented threshold."}},
                {"action": "submit_sql", "response": {"passed": False}},
            ),
        )
        with _mock_model_replies(agent, ((payload, {'input_tokens': 1, 'output_tokens': 1}) for payload in responses)):
            plan, usage = agent._request_external_repair_plan(
                [], turn, {"failure_class": "semantic_contract_gap"}
            )
        self.assertEqual(plan["recommended_action"], "submit_sql")
        self.assertEqual(usage["input_tokens"], 2)

    def test_product_repair_treats_reordered_boolean_filters_as_equivalent(self):
        first = (
            "SELECT clientref FROM customers WHERE autopay = 'Yes' "
            "AND (onlineuse = 'High' OR mobileuse = 'High')"
        )
        reordered = (
            "SELECT clientref FROM customers WHERE "
            "(onlineuse = 'High' OR mobileuse = 'High') AND autopay = 'Yes'"
        )
        self.assertEqual(
            InteractiveSQLAgent._fingerprint(first),
            InteractiveSQLAgent._fingerprint(reordered),
        )

    def test_product_repair_rejects_cosmetic_changes_after_external_rejection(self):
        rejected = "SELECT clientref AS customer_id FROM customers WHERE autopay = 'Yes'"
        cosmetic = (
            "select clientref as customer_id from customers /* same query */ "
            "where autopay = 'Yes'"
        )
        substantive = "SELECT coreregistry AS customer_id FROM customers WHERE autopay = 'Yes'"
        self.assertFalse(
            InteractiveSQLAgent._has_substantive_sql_change(rejected, cosmetic)
        )
        self.assertTrue(
            InteractiveSQLAgent._has_substantive_sql_change(rejected, substantive)
        )

    def test_product_repair_allows_distinct_order_and_output_contract_changes(self):
        previous = "SELECT clientref AS customer_id FROM customers"
        for candidate in (
            "SELECT DISTINCT clientref AS customer_id FROM customers",
            previous + " ORDER BY clientref",
            previous + " LIMIT 1",
            "SELECT clientref AS required_id FROM customers",
        ):
            with self.subTest(candidate=candidate):
                self.assertTrue(
                    InteractiveSQLAgent._has_substantive_sql_change(previous, candidate)
                )

    def test_schema_relationship_candidates_require_public_identifier_evidence(self):
        schema = """
        CREATE TABLE vendors (
            vendregistry INTEGER,
            mktref INTEGER,
            FOREIGN KEY (mktref) REFERENCES markets(mktregistry)
        );
        CREATE TABLE markets (mktregistry INTEGER, mktdenom TEXT);
        CREATE TABLE notes (vendor_label TEXT);
        """
        candidates = InteractiveSQLAgent._schema_relationship_candidates(schema)
        self.assertIn(
            {
                "source_table": "vendors",
                "source_column": "mktref",
                "target_table": "markets",
                "target_column": "mktregistry",
                "reason": "declared_foreign_key",
            },
            candidates,
        )
        self.assertFalse(any(item["target_table"] == "notes" for item in candidates))

    def test_join_evidence_is_observational_and_accepts_reversed_equality(self):
        schema = """
        CREATE TABLE vendors (
            vendregistry INTEGER,
            mktref INTEGER,
            FOREIGN KEY (mktref) REFERENCES markets(mktregistry)
        );
        CREATE TABLE markets (mktregistry INTEGER, mktdenom TEXT);
        """
        evidence = InteractiveSQLAgent._join_evidence(
            "SELECT m.mktdenom FROM markets m JOIN vendors v ON m.mktregistry = v.mktref",
            schema,
        )
        self.assertEqual(
            evidence["validated_joins"],
            [{"left": "markets.mktregistry", "right": "vendors.mktref"}],
        )
        self.assertEqual(evidence["unvalidated_joins"], [])

    def test_direct_debug_plan_preserves_final_submission_for_generic_rejection(self):
        agent = object.__new__(InteractiveSQLAgent)
        agent.external_feedback_repair = ExternalFeedbackRepairPolicy(
            enabled=True,
            direct_debug_on_generic_rejection=True,
        )
        turn = InteractiveExtractionTurn(
            task_id="task",
            mode="c-interact",
            phase=1,
            objective="List the requested records.",
            feedback="SQL was rejected.",
            allowed_actions=("ask_user", "submit_sql"),
            action_descriptions={},
            history=(
                {
                    "action": "submit_sql",
                    "arguments": {"sql": "SELECT 1"},
                    "response": {"passed": False},
                },
            ),
        )
        plan = agent._direct_debug_repair_plan(
            turn, {"failure_class": "semantic_contract_gap"}
        )
        self.assertEqual(plan["recommended_action"], "submit_sql")
        self.assertTrue(plan["direct_debug"])

    def test_business_term_guard_uses_only_public_query_text(self):
        terms = undefined_business_terms(
            "Rank sites by an Observability Index (AOI) using detection thresholds."
        )
        self.assertIn("AOI", terms)
        self.assertIn("Observability Index", terms)
        self.assertIn("thresholds", terms)


def load_tasks_from_rows(rows):
    from tableflow_bench.extraction.bird_interact.models import BirdTask

    return [BirdTask.from_mapping(row) for row in rows]


class SubmitAgent:
    backend_name = "fake"

    def next_action(self, state):
        return BirdAction.from_mapping({"action": "submit_sql", "arguments": {"sql": "SELECT 1"}}), {
            "input_tokens": 3,
            "output_tokens": 1,
        }


class InspectTaskAgent:
    backend_name = "inspect"
    runtime_metadata = {}

    def __init__(self):
        self.seen_raw = {}
        self.initial_context = {}

    def next_action(self, state):
        self.seen_raw = state.task.raw
        self.initial_context = state.history[0]["response"]
        return BirdAction.from_mapping(
            {"action": "submit_sql", "arguments": {"sql": "SELECT 1"}}
        ), {"input_tokens": 1, "output_tokens": 1}


class AskForeverAgent:
    backend_name = "ask-forever"
    runtime_metadata = {}

    def next_action(self, state):
        return BirdAction.from_mapping(
            {"action": "ask_user", "arguments": {"text": "Please clarify."}}
        ), {"input_tokens": 1, "output_tokens": 1}


class NativeSubmitAgent:
    backend_name = "native-fake"
    runtime_metadata = {"native_mcp_tools": True}

    def configure_services(self, _urls):
        return None

    def run_native_phase(self, state):
        self.last_task = state.task.raw
        return NativePhaseResult(
            actions=[
                {
                    "phase": state.phase,
                    "action": "submit_sql",
                    "arguments": {"sql": "SELECT 1"},
                    "response": {"passed": True, "reward": 1.0, "has_follow_up": False},
                    "bird_coin_cost": 3.0,
                }
            ],
            usage={"input_tokens": 2, "output_tokens": 1, "cached_input_tokens": 0},
        )


class NativeNoActionAgent:
    backend_name = "native-empty"
    runtime_metadata = {"native_mcp_tools": True}

    def run_native_phase(self, _state):
        return NativePhaseResult(terminal_reason="no_mcp_actions")


class NativeFollowUpCaptureAgent:
    backend_name = "native-follow-up"
    runtime_metadata = {"native_mcp_tools": True}

    def run_native_phase(self, state):
        if state.phase == 2:
            self.phase_two_history = list(state.history)
        return NativePhaseResult(
            actions=[
                {
                    "phase": state.phase,
                    "action": "submit_sql",
                    "arguments": {"sql": "SELECT 1"},
                    "response": {
                        "passed": True,
                        "reward": 0.7 if state.phase == 1 else 0.3,
                        "has_follow_up": state.phase == 1,
                        "follow_up_query": "next" if state.phase == 1 else "",
                    },
                    "bird_coin_cost": 3.0,
                }
            ]
        )


class CaptureAllowedActionsAgent:
    backend_name = "capture"
    runtime_metadata = {}

    def __init__(self):
        self.allowed_actions = []
        self.reserves = []

    def next_action(self, state):
        self.allowed_actions.append(list(state.allowed_actions))
        self.reserves.append(state.reserved_submit_budget)
        return BirdAction.from_mapping(
            {"action": "submit_sql", "arguments": {"sql": "SELECT 1"}}
        ), {"input_tokens": 1, "output_tokens": 1}


class FakeBirdClient:
    def __init__(self):
        self.phase = 1
        self.cleaned = []
        self.submit_calls = 0

    def initialize(self, **_kwargs):
        return None

    def cleanup(self, task_id):
        self.cleaned.append(task_id)

    def submit(self, _task_id, _sql):
        self.submit_calls += 1
        if self.phase == 1:
            return {"passed": True, "reward": 0.7, "has_follow_up": True, "follow_up_query": "next"}
        return {"passed": True, "reward": 0.3, "has_follow_up": False}

    def phase_transition(self, _task_id):
        self.phase = 2

    def schema(self, _task_id): return "CREATE TABLE t(id INT)"
    def column_meanings(self, _task_id): return ""
    def column_meaning(self, *_args): return ""
    def knowledge_names(self, _task_id): return []
    def knowledge(self, *_args): return "[]"
    def ask_user(self, *_args): return ""
    def execute(self, *_args): return {"success": True}


class RejectingBirdClient(FakeBirdClient):
    def submit(self, _task_id, _sql):
        self.submit_calls += 1
        return {"passed": False, "reward": 0.0, "has_follow_up": False}


class MissingSchemaClient:
    def __init__(self, *_args, **_kwargs):
        self.cleaned = False

    def initialize(self, **_kwargs):
        return None

    def schema(self, _task_id):
        return "Schema not available"

    def execute(self, _task_id, _sql):
        return {"success": True}

    def cleanup(self, _task_id):
        self.cleaned = True
