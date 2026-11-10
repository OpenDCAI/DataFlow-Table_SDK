# BIRD-Interact Extraction Evaluation

> Current review entry: [Extraction freeze and acceptance guide](../../../docs/extraction_freeze_review.md).
> The sections below retain historical protocols. In particular Spider2-Lite
> (547 tasks) is not Spider2-DBT (the measured 67-task source-available cohort).
> Historical campaign launchers are not a clean-checkout quick start. Use
> `python -m tableflow_bench.extraction doctor` for a no-network environment check.
> BIRD service preflight may call the paid user simulator.

This package evaluates only the DataFlow-Table Extraction module on the official
BIRD-Interact Lite services. It compares `our`, `claude-code`, and `codex`
through one mode-faithful action runner. Public benchmark data, controlled
GT/test cases, API keys, Docker state, raw trajectories, and results are local
and gitignored; only data-free manifests, code, tests, and aggregate reports are
committed.

## Setup

Start the official BIRD ADK services in WSL and PostgreSQL in Docker Desktop.
The runner requires database, user-simulator, and system-agent health endpoints
on ports 6002, 6001, and 6000. When the team gateway lacks the Responses API,
start `scripts/start_codex_gateway_proxy.ps1` in a dedicated PowerShell window
for Codex's localhost-only protocol bridge.

The same localhost-only LiteLLM bridge also lets Claude Code use an
OpenAI-compatible gateway model. Claude Code natively sends Anthropic Messages,
whereas the gateway exposes GPT and DeepSeek through OpenAI-compatible routes;
the bridge only translates that wire protocol and does not alter prompts,
tools, task data, or scoring. Claude-family models remain on their native
gateway path. Start a GPT/DeepSeek bridge for Claude Code:

```powershell
packages/tableflow-bench/extraction/scripts/start_claude_messages_bridge.ps1 `
  -Port 4013 `
  -Models gpt-5.6-terra,deepseek-v4-flash

$env:BIRD_CLAUDE_API_BASE = "http://127.0.0.1:4013/v1"
```

Codex requires an OpenAI/Responses bridge. Point `BIRD_CODEX_API_BASE` to the
default bridge for Claude/GPT models. The DeepSeek gateway route lacks
`/responses`, so start `scripts/start_codex_responses_bridge.ps1` separately
and set `BIRD_CODEX_DEEPSEEK_API_BASE` for `deepseek-v4-flash`. That local-only
bridge converts Responses requests to Chat Completions and maps the action
schema to ordinary function declarations; it neither adds tools nor changes the
task prompt, data, scoring, or model. Keep those dedicated PowerShell windows
open while the batch runs. The large-scale runner checks `/v1/models` locally
and stops before model calls if either bridge does not advertise its assigned
model.

```powershell
pip install -e .
pip install -e "packages/tableflow-bench[bird]"
packages/tableflow-bench/extraction/scripts/initialize_bird_eval_environment.ps1

python -m tableflow_bench.extraction.bird_interact.cli preflight `
  --data <local-controlled-data>/bird_interact_with_gt.jsonl `
  --mode c-interact --backend our `
  --db-service http://127.0.0.1:6002 `
  --user-service http://127.0.0.1:6001 `
  --system-service http://127.0.0.1:6000 `
  --model claude-sonnet-5 `
  --output <local-results>/preflight_our_c.json
```

Repeat preflight for all backends and modes. It checks service lifecycle,
public/controlled data consistency, CLI version, model configuration, and user
simulator readiness before model calls.

After a Windows restart, run the following before resuming a batch. The first
script restores the saved user-level gateway settings without echoing the key;
the second starts or replaces only the three localhost protocol bridges and
waits until each advertises its assigned models. Start the official BIRD WSL
services separately if their health endpoints are not already available.

```powershell
packages/tableflow-bench/extraction/scripts/initialize_bird_eval_environment.ps1
packages/tableflow-bench/extraction/scripts/start_bird_protocol_bridges.ps1 -ReplaceExisting
```

## Reproducible runs

Manifests contain only task IDs, seed, public strata, and source SHA-256.
Use `scripts/run_formal_resumable.ps1` for formal batches. It validates selected
preflights, rotates backend order, appends and fsyncs every JSONL record, and
uses `--resume` to rerun only incomplete tasks in a new isolated database.

```powershell
packages/tableflow-bench/extraction/scripts/run_formal_resumable.ps1 `
  -Modes c-interact,a-interact -StartAt 1 -EndAt 15 `
  -ResultDirectory packages/tableflow-bench/extraction/results/<run-id>
```

The runner passes adapters only public task fields; GT SQL, test cases, Oracle
knowledge, and ambiguity annotations remain scorer-only. `a-interact` follows
official bird-coin budgets. `c-interact` uses official free context and the
official clarification/debug pattern. Malformed headless CLI output after one
formatting retry is recorded as `agent_failure`, not infrastructure failure.

## Aggregate results

```powershell
python -m tableflow_bench.extraction.bird_interact.cli summarize `
  --records <local-results>/*.jsonl `
  --input-price <USD-per-million-input-tokens> `
  --output-price <USD-per-million-output-tokens> `
  --cached-input-price <USD-per-million-cached-tokens> `
  --summary-output <local-results>/summary.json `
  --report-output <local-results>/report.md
```

Cost is `(input * input_price + output * output_price + cached_input *
cached_price) / 1,000,000`. If gateway pricing is unavailable, report cost as
`unavailable`; never infer it from wall-clock time.

## 2026-08 large-scale protocol

The final Extraction study has two distinct benchmark contracts. They must not
be merged into one score or launched before their own preflight succeeds.

| Benchmark | Formal population | Repetitions | Models | External execution dependency |
| --- | ---: | ---: | --- | --- |
| BIRD-Interact Lite-exp | 300 `a-interact` tasks | 3 valid runs | `claude-sonnet-5`, `gpt-5.6-terra`, `deepseek-v4-flash` | Official BIRD services plus Docker PostgreSQL |
| Spider 2.0-Lite | 547 tasks | 3 valid runs | same three models | SQLite pack, BigQuery credential, Snowflake credential, official evaluator |

For BIRD, use the committed 300-task manifest and the resumable runner. Every
`backend × model × replicate` writes to a separate append-only JSONL file.
Transient infrastructure records remain in that raw file, but a retry does not
consume one of the three valid repeats. The runner rotates all combinations by
task index to avoid systematically favoring one backend while the gateway is
under load.

Some gateway models emit private reasoning before the JSON action required by
the interactive protocol. If that exhausts the response budget, opt into the
provider capability setting for the affected model only. This does not change
the task, tools, prompt, scoring, or autonomous one-shot Extraction path:

```powershell
$env:BIRD_DISABLE_REASONING_MODELS = "deepseek-v4-flash"
```

Set `BIRD_DISABLE_MODEL_REASONING=1` only when every selected `our` model has
been independently verified to support that request option. The chosen setting
is recorded in each run's metadata.

```powershell
packages/tableflow-bench/extraction/scripts/run_bird_large_scale_resumable.ps1 `
  -StartAt 1 -EndAt 15 `
  -ResultDirectory packages/tableflow-bench/extraction/results/<run-id>
```

Resume the same command with the next range, or repeat an interrupted range:
completed task/replicate records are retained and skipped. After all runs,
aggregate only complete three-run groups and retain the raw JSONL as the audit
source:

The large-scale runner fsyncs each task record. If a gateway, Docker service,
or bridge remains unavailable after its bounded retry budget, it records that
infrastructure failure, continues with the remaining combinations, and writes
`batch_status_<start>_<end>.json`. Restart the local services and rerun the
same range with the same result directory; only the pending infrastructure
records are attempted again. Use `-StopOnInfraFailure` only for interactive
debugging, not overnight batches.

For a fair BIRD comparison, `our` and both headless baselines use the same
600-second per-model-turn timeout. The BIRD adapter defaults to prompt-enforced
JSON actions because some OpenAI-compatible gateways reject or stall their
native `json_object` transport. The action is still parsed and validated
strictly, and this setting does not remove schema access, `ask_user`, SQL
execution, external-feedback Repair, or final submission. Both settings are
recorded in every result and batch status; override them only for a documented
transport ablation:

```powershell
packages/tableflow-bench/extraction/scripts/run_bird_large_scale_resumable.ps1 `
  -OurStructuredOutputMode prompt -OurTimeoutSeconds 600
```

```powershell
python -m tableflow_bench.extraction.bird_interact.cli summarize-replicates `
  --records <run-id>/a-interact/*/replicate-*/*.jsonl `
  --expected-replicates 3 --expected-task-count 300 `
  --input-price <USD-per-million-input-tokens> `
  --output-price <USD-per-million-output-tokens> `
  --summary-output <run-id>/summary.json `
  --report-output <run-id>/summary.md
```

For Spider, first run the no-model preflight. It validates the 547-task public
manifest, task-specific DDL and documentation, local SQLite archive, cloud
credentials, and the ability of the installed official evaluator to execute all
selected dialects. It never reads gold SQL or result files.

```powershell
$env:SPIDER2_ROOT = "<local-official-Spider2-repository>"
$env:SPIDER2_BIGQUERY_CREDENTIAL = "<local-bigquery-credential-json>"
$env:SPIDER2_SNOWFLAKE_CREDENTIAL = "<local-snowflake-credential-json>"
packages/tableflow-bench/extraction/scripts/prepare_spider2_large_scale.ps1
```

`initialize_spider2_eval_environment.ps1` stores the local public-resource
paths and gateway settings for the current Windows user, without writing a key
to the repository. When Snowflake access arrives, save its credential JSON
outside the repository and set `SPIDER2_SNOWFLAKE_CREDENTIAL` to that path.

The Spider generator writes only SQL. A separate credentialed executor runs
that SQL and writes per-task CSVs; then the unmodified official scorer compares
the CSVs in its documented `exec_result` mode. This covers the upstream
evaluator's current lack of a direct `sf_*` SQL branch without exposing gold to
an agent or changing scoring.

```powershell
packages/tableflow-bench/extraction/scripts/run_spider2_large_scale_resumable.ps1 `
  -StartAt 1 -EndAt 15 `
  -ResultDirectory packages/tableflow-bench/extraction/results/<run-id>

python -m tableflow_bench.extraction.spider2.cli execute `
  --data $env:SPIDER2_ROOT/spider2-lite/spider2-lite.jsonl `
  --manifest packages/tableflow-bench/extraction/manifests/spider2_lite_547_seed20260823.json `
  --spider-root $env:SPIDER2_ROOT/spider2-lite `
  --sql-directory <run-id>/claude-sonnet-5/replicate-01/our_sql `
  --csv-directory <run-id>/claude-sonnet-5/replicate-01/our_csv `
  --output <run-id>/claude-sonnet-5/replicate-01/our_execution.jsonl `
  --resume

packages/tableflow-bench/extraction/scripts/score_spider2_exec_results.ps1 `
  -ResultCsvDirectory <run-id>/claude-sonnet-5/replicate-01/our_csv `
  -Backend our -Model claude-sonnet-5 `
  -RunId spider2_large_scale_20260823_claude-sonnet-5_replicate-01_our

python -m tableflow_bench.extraction.spider2.cli summarize `
  --records <run-id>/*/replicate-*/*.jsonl `
  --official-score <run-id>/*/replicate-*/*_csv-official-score.json `
  --input-price <USD-per-million-input-tokens> `
  --output-price <USD-per-million-output-tokens> `
  --cached-input-price <USD-per-million-cached-tokens> `
  --output <run-id>/summary.json
```

### Spider 2.0 DBT capability check

`spider2-dbt` is a separate project-editing benchmark and must not be reported
as a SQL-only Extraction score. For an Our-only capability check, use
`project_actions`: the model can list and search the public workspace, read and
write dbt project files, and run bounded dbt commands in an isolated copy. It
does not read scorer gold, mutate the source benchmark project, or reuse task
state. The older `legacy_json` mode remains available for backward-compatible
adapter tests; it intentionally exposes fewer actions. `native_tools` is an
optional provider-function-calling experiment and should be selected only after
the configured gateway has passed a tool-call smoke test.

For parity with the official examples, the isolated workspace retains the
public `dbt_packages` dependencies while excluding scorer gold, build output,
logs, and repository metadata. Our can issue read-only DuckDB queries, receives
SQL and DBT failures as repair feedback, and runs DBT under UTF-8 on Windows.
A successful result requires an SQL model edit followed by an effective `dbt
run` or `dbt build`; documentation-only finishes are rejected. If the base
action budget ends after an SQL edit but before a successful rebuild, at most
four recorded validation-grace actions are allowed.

```powershell
packages/tableflow-bench/extraction/scripts/initialize_spider2_dbt_eval_environment.ps1
packages/tableflow-bench/extraction/scripts/run_spider2_dbt_resumable.ps1 `
  -StartAt 1 -EndAt 3 -Backends our `
  -OurAgentMode project_actions -OurMaxTurns 48 `
  -ResultDirectory packages/tableflow-bench/extraction/results/<run-id>
```

Each task record is appended and fsynced before the next task starts. Rerun the
same range and result directory after an interruption: completed records are
kept, while transient connection failures are recorded as `infra_failure` and
remain eligible for a later retry.

### Unattended local queue

For the verified Sonnet configuration, `run_extraction_evaluation_queue.ps1`
serializes BIRD (`Our`, Claude Code, Codex; 300 tasks) followed by Spider2-DBT
(`Our`; 67 local tasks) into 15-task resumable batches. It reads saved
user-level environment variables, restores Docker, the official BIRD database
and WSL services when needed, and never stores credentials in its state or log
files. The companion installer registers a local recurring task, so a reboot,
sleep interruption, or temporary service outage resumes from the append-only
JSONL records rather than restarting completed work.

```powershell
packages/tableflow-bench/extraction/scripts/install_extraction_evaluation_queue_autostart.ps1
schtasks /Run /TN "\\DataFlowTableExtractionEvaluationQueue"
```

The queue is deliberately serial: concurrent benchmark jobs would compete for
the same model gateway and make per-task latency measurements non-comparable.
To remove the recurring local task later without touching raw results, run
`install_extraction_evaluation_queue_autostart.ps1 -Remove`.
