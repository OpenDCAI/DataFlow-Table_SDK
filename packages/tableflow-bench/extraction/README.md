# BIRD-Interact Extraction Evaluation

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

```powershell
packages/tableflow-bench/extraction/scripts/run_bird_large_scale_resumable.ps1 `
  -StartAt 1 -EndAt 15 `
  -ResultDirectory packages/tableflow-bench/extraction/results/<run-id>
```

Resume the same command with the next range, or repeat an interrupted range:
completed task/replicate records are retained and skipped. After all runs,
aggregate only complete three-run groups and retain the raw JSONL as the audit
source:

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

The currently checked official Spider repository reports an August 2026
Snowflake access outage, and its bundled `evaluate.py` does not execute `sf_*`
SQL directly. The preflight deliberately blocks a full 547-task launch until
the team supplies an official Snowflake-capable execution/scoring path. This is
an environment limitation, not a zero-score result.
