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
