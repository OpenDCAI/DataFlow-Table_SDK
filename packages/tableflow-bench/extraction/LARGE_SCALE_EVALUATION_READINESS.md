# Extraction Large-Scale Evaluation Readiness

## Scope locked from the 2026-08-23 project specification

The final study compares `our`, Claude Code, and Codex on the Extraction module
only. Each route is evaluated with `claude-sonnet-5`, `gpt-5.6-terra`, and
`deepseek-v4-flash`; each task/model/backend combination requires three valid
runs. API/service failures remain in raw records and are retried, rather than
being counted as a valid replicate.

| Benchmark | Tasks per run | Configurations | Total backend-task episodes |
| --- | ---: | ---: | ---: |
| BIRD-Interact Lite-exp, `a-interact` | 300 | 3 backends x 3 models x 3 runs | 8,100 |
| Spider 2.0-Lite | 547 | 3 backends x 3 models x 3 runs | 14,769 |
| Total | - | - | 22,869 |

This count treats an episode as one backend on one task in one declared run. It
does not mislabel all three backends as a single task run.

## Implemented before model calls

- The BIRD 300-task, seed `20260823` manifest is committed and data-free.
- `run_bird_large_scale_resumable.ps1` stores a separate append-only JSONL for
  every model, backend, and replicate; it can resume range-by-range.
- `summarize-replicates` reports mean, minimum, maximum, and spread across only
  complete declared replicates while preserving transient retry records.
- Spider has a committed 547-task public manifest plus no-model preflight for
  public schema/docs, SQLite archive, BigQuery/Snowflake credentials, and the
  bundled official evaluator.
- No benchmark code reads BIRD GT/Oracle/test cases or Spider gold SQL while an
  agent is running. All data, credentials, trajectories, preflights, and
  results are gitignored.

## Required external inputs

### BIRD

- Team gateway base URL/key with access to all three requested model IDs.
- Docker PostgreSQL and the official BIRD database/user-simulator services.
- Current headless Claude Code and Codex installations. The preflight records
  the actual CLI version and rejects a resolved model different from the
  requested model.
- A localhost LiteLLM protocol bridge for GPT/DeepSeek when used through
  Claude Code. The team gateway exposes those models through its
  OpenAI-compatible route, while Claude Code emits Anthropic Messages. This is
  a transport-only conversion; prompts, MCP tools, public task view, action
  budgets, and scoring remain unchanged. Set `BIRD_CLAUDE_API_BASE` to the
  bridge and the runner will verify its advertised model list before spending
  evaluation budget.
- The BIRD `our` adapter retains the full interactive Direct + Repair pipeline
  and uses the same 600-second per-turn timeout as Claude Code and Codex. Its
  default prompt-enforced JSON transport is a gateway-compatibility choice,
  not a capability reduction: schema/knowledge tools, `ask_user`, execution,
  external rejection Repair, and submission remain available. Timeout and
  transport mode are written to every result for audit.

### Spider 2.0-Lite

- Official Spider2 checkout, including the public resource tree.
- The local SQLite database archive downloaded to
  `spider2-lite/resource/databases/spider2-localdb`.
- BigQuery service-account credential with access to the Lite data.
- Snowflake credential with access to the Lite data. This is the sole remaining
  external blocker on the current machine.
- The checked upstream evaluator does not directly execute Snowflake SQL, but
  it does officially score CSV results in `exec_result` mode. The committed
  generic executor therefore runs generated SQL through each credentialed
  dialect and hands the resulting CSVs to the unmodified official scorer. It
  has no gold-path access.

## Budget gate

The gateway pricing page lists, for the default group, approximately:

| Model | Input USD / M tokens | Output USD / M tokens |
| --- | ---: | ---: |
| `claude-sonnet-5` | 2.00 | 10.00 |
| `gpt-5.6-terra` | 2.0834 | 12.5004 |
| `deepseek-v4-flash` | 1.80 | 5.40 |

Using the prior 150-task BIRD `a-interact` trajectories as a *planning proxy*,
not as a final result, the new BIRD configuration is estimated at about
`$2.33k` excluding cached-input charges and `$4.34k` if cached input is billed
at the normal input rate. This is 300 tasks x 3 repeats x 3 models x 3
backends. It excludes Spider model cost and BigQuery/Snowflake query cost.

The additional `$2k` API allowance may therefore be insufficient even before
Spider. Before launching the complete BIRD matrix, confirm the team key's group
multiplier and approved total budget. A 15-task multi-model smoke is the first
allowed model spend; only after it verifies resolved models, usage attribution,
and per-model token volume should the large run begin.

## Launch order

1. Run BIRD preflight for all nine `backend x model` combinations.
2. Run BIRD 15-task paired smoke for all requested models, inspect raw usage and
   resolved model IDs, and update the cost projection with observed tokens.
3. Obtain written budget confirmation before starting the 8,100 BIRD episodes.
4. Resolve the Spider credential/evaluator gate, then run its own no-model
   preflight and small smoke. Spider cannot be substituted with BIRD or folded
   into BIRD metrics.
5. Run formal batches in fixed ranges, preserve raw JSONL and official scorer
   outputs, and only report completed three-replicate groups.
