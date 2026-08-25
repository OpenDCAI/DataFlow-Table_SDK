import json
import unittest

from tableflow_bench.extraction.bird_interact.metrics import summarize
from tableflow_bench.extraction.bird_interact.replicates import summarize_replicates
from tableflow_bench.extraction.bird_interact.models import BirdRunRecord, RunPricing
from tableflow_bench.extraction.bird_interact.adapters import (
    CodexAdapter,
    HeadlessCLIAdapter,
    _headless_prompt,
    _interactive_turn_from_state,
    _native_prompt,
    _read_mcp_events,
    _normalize_usage,
    _parse_cli_output,
    _platform_command,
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
from tableflow_bench.extraction.bird_interact.runner import BirdRunner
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


class BirdInteractTests(unittest.TestCase):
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

    def test_resume_retries_infrastructure_failure(self):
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
        with TemporaryDirectory() as directory:
            output = Path(directory) / "records.jsonl"
            output.write_text(
                "\n".join(json.dumps(record.to_dict()) for record in (complete, failed)) + "\n",
                encoding="utf-8",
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
            ), patch.object(BirdServiceClient, "cleanup"):
                report = run_preflight(
                    data_path=data,
                    mode="c-interact",
                    backend="our",
                    service_urls={"db_service": "http://example.invalid", "user_service": "http://example.invalid"},
                )
        simulator_check = next(check for check in report.checks if check["name"] == "official_user_simulator")
        self.assertEqual(simulator_check["status"], "fail")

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
            patch("tableflow_bench.extraction.bird_interact.adapters.subprocess.run", side_effect=[invalid, valid]) as run,
            patch("tableflow_bench.extraction.bird_interact.adapters._platform_command", side_effect=lambda command: command),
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
        agent._request_json = lambda *_args, **_kwargs: next(responses)
        turn = InteractiveExtractionTurn(
            task_id="generic-task",
            mode="interactive",
            phase=1,
            objective="Return one value.",
            feedback="",
            allowed_actions=("submit_sql",),
            action_descriptions={},
        )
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
        agent._request_json = lambda *_args, **_kwargs: next(responses)
        turn = InteractiveExtractionTurn(
            task_id="generic-task",
            mode="interactive",
            phase=1,
            objective="Return one value.",
            feedback="",
            allowed_actions=("ask_user", "submit_sql"),
            action_descriptions={},
        )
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
        agent._request_json = lambda *_args, **_kwargs: (
            next(responses),
            {"input_tokens": 1, "output_tokens": 1, "cached_input_tokens": 0},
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
        agent._request_json = lambda *_args, **_kwargs: (
            next(responses),
            {"input_tokens": 1, "output_tokens": 1, "cached_input_tokens": 0},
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
            "SELECT DISTINCT clientref AS id FROM customers WHERE autopay = 'Yes' "
            "ORDER BY clientref"
        )
        substantive = "SELECT coreregistry AS customer_id FROM customers WHERE autopay = 'Yes'"
        self.assertFalse(
            InteractiveSQLAgent._has_substantive_sql_change(rejected, cosmetic)
        )
        self.assertTrue(
            InteractiveSQLAgent._has_substantive_sql_change(rejected, substantive)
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
