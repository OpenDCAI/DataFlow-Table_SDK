# DataFlow Table Processing SDK-CC

`processing_sdk_cc` is the public framework package for the multi-agent Claude Agent
SDK processing route. It keeps the full execution flow in a compact structure
similar to `DataFlow-Table_SDK/analysis`.

The stable implementation lives under `processing_sdk_cc.internal`. Public code
should import the framework layer first; `internal` is present so this standalone
folder can run without depending on the historical experiment tree.

## Directory Layout

```text
processing_sdk_cc/
  processing_entry.py      # Public entry: ProcessingTask -> run_task
  config.py                # Model, endpoint, budget, sandbox settings
  agents/
    orchestrator.py        # Main Claude SDK orchestrator
    subagents.py           # CSV/workbook/code/critic/repair-style specialists
  prompts/
    system_prompts.py      # Route prompts and guardrail instructions
  tools/
    processing_tools.py    # Public MCP table/workbook tools
  sandbox/
    python_runner.py       # Stable generated-code execution
  hygiene/
    code_sanitizer.py      # Low-cost code hygiene before execution
  memory/
    experience_replay.py   # Reusable lessons and failure patterns
    internalized_principles.py # Compact workflow principles
    lesson_bank.py         # Data-driven YAML lesson matching
    lesson_registry.py     # Compact lesson registry
    reflection_router.py   # Failure signature -> lesson/skill -> repair scope
    script_replay.py       # Optional public-fingerprint script replay
    skill_registry.py      # Small reusable table-processing skills
    lessons/
      core_table_lessons.yaml
  finalizers/
    csv_finalizer.py       # CSV normalization/finalization
    workbook_finalizer.py  # Workbook normalization/finalization
  runtime/
    runner.py              # Preserved full execution flow
  bench/
    run_task.py
    run_benchmark_smoke.py
  docs/
    architecture.md
```

## Execution Flow

```text
ProcessingTask
  -> compact public profile
  -> lesson/script replay lookup
  -> Claude SDK orchestrator + specialist subagents
  -> solution.py
  -> code hygiene sanitizer
  -> stable Python sandbox
  -> CSV/workbook public finalizers
  -> bounded repair when allowed
  -> transcript.json + run_summary.json + artifacts
```

## Why This Shape

The older experimental tree grew around benchmark iterations, so the runtime,
reports, guardrails, replay logic, and benchmark scripts were hard to scan.
This package separates the route by responsibility:

- `agents` decides and writes.
- `tools` exposes public file inspection.
- `sandbox` executes generated code.
- `hygiene` prevents avoidable code failures.
- `memory` recalls reusable lessons without task-id fallbacks.
- `finalizers` normalize output artifacts.
- `runtime` connects the flow end to end.
- `bench` keeps evaluation entry points out of product runtime.

## Principles, Skills, Lessons, And Reflection

The route separates reusable experience from Python patch code in three layers.

```text
internalized_principles
  -> small workflow behavior injected into the SDK route
skill_registry
  -> reusable methods such as join auditing or workbook target binding
memory/lessons/*.yaml
  -> sparse failure lessons selected by public evidence and deny gates
reflection_router
  -> generated code / stderr / public reports
  -> failure family
  -> skill + lesson retrieval
  -> bounded repair scope
```

Internalized principles are deliberately compact: output contract first, public
evidence first, operation lifecycle ledger, code hygiene, workbook target
binding, bounded repair, and preservation of known-good behavior.

Skills are broader reusable methods. The current core set includes:

- CSV lifecycle ledger
- join key auditor
- groupby/pivot grain controller
- sort/top-k ordering controller
- numeric formula/rounding controller
- workbook target range binder
- workbook formula/recalc controller
- artifact finalizer hygiene

Lessons are narrower and externally stored. Each lesson records:

- public trigger terms
- optional static-code / execution-error / public-report signals
- required public evidence
- deny terms that block unsafe use
- prompt lessons
- preflight checks
- repair bias
- allowed mutation scope
- optional hygiene rule codes
- optional required subagents

Example shape:

```yaml
id: csv_normalized_key_join_cardinality
modality: csv
trigger_terms: [join, merge, match, key, normalize]
required_public_evidence: [left table, right table, candidate join keys]
allowed_mutation_scope: [join_key_binding, generated_code, output_csv]
prompt_lessons:
  - Normalize keys only with public, lossless transforms.
preflight_checks:
  - List key columns, join type, unmatched counts, and row-count expectation.
repair_bias:
  - Repair key binding/cardinality before rewriting downstream logic.
```

This keeps learned failure patterns inspectable and reversible. Python remains
the interpreter for matching, sanitizer execution, finalization, and bounded
repair; the lesson content lives in YAML.

Useful environment controls:

```bash
DF_PROCESSING_SDK_LESSON_BANK_PATH=/path/to/custom_lessons
DF_PROCESSING_SDK_DISABLE_LESSONS=lesson_a,lesson_b
DF_PROCESSING_SDK_ENABLE_ONLY_LESSONS=lesson_c
DF_PROCESSING_SDK_HYGIENE_MEMORY_PROFILE=sdk_memory_v1
DF_PROCESSING_SDK_DISABLE_HYGIENE_MEMORY_RULES=rule_x
```

Public API:

```python
from processing_sdk_cc.memory import (
    build_lesson_bank_context,
    build_reflection_context,
    build_skill_context,
    lesson_bank_manifest,
)

print(lesson_bank_manifest()["lesson_count"])
```

Preservation gate:

```python
from processing_sdk_cc.runtime import evaluate_dual_preservation_gate

report = evaluate_dual_preservation_gate({
    "datasets": {
        "ritbench": {"success": 75, "total": 90, "counting_rule": "one_pass_online"},
        "spreadsheetbench": {"success": 356, "total": 400, "counting_rule": "online_route_union"},
    }
})
print(report["passed"])
```

The reflection router is used after an unsuccessful attempt. It never sees gold
or evaluator diffs. It only receives public task/profile context, generated
code, execution stderr/stdout, hygiene reports, and public finalizer reports.
It can recommend repair scopes such as `output_path`, `final_projection`,
`join_key_binding`, `aggregation_block`, `target_range`, or `formula_cells`.

## Minimal Use

```python
from pathlib import Path

from processing_sdk_cc import ProcessingClaudeSDKEntry, ProcessingTask

task = ProcessingTask(
    task_id="example",
    task_objective="Transform the input table and write gt.csv.",
    input_paths=[Path("input.csv")],
    output_dir=Path("runs/example"),
)

result = ProcessingClaudeSDKEntry().run_task(task)
print(result.runtime_accepted, result.output_path)
```

## Test And Smoke Commands

From `DataFlow-Table_SDK`:

```bash
python -m pytest tests/test_lesson_bank.py
python -m processing_sdk_cc.bench.export_memory_manifest \
  --output-dir runs/memory_manifest
python -m processing_sdk_cc.bench.run_task \
  --task "Read input.csv and write gt.csv with the same rows." \
  --input /path/to/input.csv \
  --output-dir runs/smoke \
  --model claude-sonnet-4-6-thinking \
  --provider-timeout-sec 120 \
  --provider-retries 2 \
  --provider-retry-delay-sec 3
python -m processing_sdk_cc.bench.observe_run_diagnostics \
  --root runs/smoke \
  --output-dir runs/smoke/observation_diagnostics
```

To freeze and replay a successful checkpoint without model calls:

```bash
python -m processing_sdk_cc.bench.build_script_replay_library \
  --run-root runs/<successful_run_root> \
  --output-dir artifacts/processing_sdk_cc/script_replay_libraries/<checkpoint_name> \
  --ritbench-root ../Dataflow-Table/data/RITBench_sample \
  --spreadsheetbench-root ../Dataflow-Table/data/SpreadsheetBench_verified_400_public

python -m processing_sdk_cc.bench.run_benchmark_smoke \
  --dataset ritbench \
  --dataset-root ../Dataflow-Table/data/RITBench_sample \
  --tasks T015 \
  --output-root runs/replay_only_t015 \
  --script-replay \
  --script-replay-only \
  --script-replay-library artifacts/processing_sdk_cc/script_replay_libraries/<checkpoint_name>/script_replay_library.jsonl \
  --repair-rounds 0 \
  --model replay-only
```

`--script-replay-only` is the reproducibility mode: a public-fingerprint match
executes the frozen script, while a miss fails without contacting the provider.
The replay fingerprint uses public task text and public input artifact hashes;
it does not use task id, gold, evaluator score, or hidden expected values. See
`processing_sdk_cc/docs/reproducible_accuracy_checkpoint.md` for the current
full replay checkpoint.

Current replay-only checkpoint:

| Dataset | Replay library | Runtime success | Offline success |
| --- | --- | ---: | ---: |
| RITBench90 | `artifacts/processing_sdk_cc/script_replay_libraries/rit90_hybrid_repro_checkpoint_20260624/script_replay_library.jsonl` | 75/90 = 83.33% | 75/90 = 83.33% |
| SpreadsheetBench400 | `artifacts/processing_sdk_cc/script_replay_libraries/spreadsheet400_outcomes_exact_checkpoint_20260624/script_replay_library.jsonl` | 356/400 = 89.00% | 356/400 = 89.00% |

Full replay commands:

```bash
python -m processing_sdk_cc.bench.run_benchmark_smoke \
  --dataset ritbench \
  --dataset-root ../Dataflow-Table/data/RITBench_sample \
  --output-root runs/replay_only_rit90_hybrid_checkpoint_final_20260624 \
  --script-replay \
  --script-replay-only \
  --script-replay-library artifacts/processing_sdk_cc/script_replay_libraries/rit90_hybrid_repro_checkpoint_20260624/script_replay_library.jsonl \
  --repair-rounds 0 \
  --max-workers 12 \
  --model replay-only-hybrid

python -m processing_sdk_cc.bench.run_benchmark_smoke \
  --dataset spreadsheetbench \
  --dataset-root ../Dataflow-Table/data/SpreadsheetBench_verified_400_public \
  --output-root runs/replay_only_spreadsheet400_exact_checkpoint_fixed_20260624 \
  --script-replay \
  --script-replay-only \
  --script-replay-library artifacts/processing_sdk_cc/script_replay_libraries/spreadsheet400_outcomes_exact_checkpoint_20260624/script_replay_library.jsonl \
  --repair-rounds 0 \
  --max-workers 12 \
  --model replay-only-spreadsheet-exact \
  --no-excel-recalc
```

`export_memory_manifest` now writes the internalized-principles, skill-registry,
lesson-bank, reflection-router, hygiene-memory, and guardrail manifests. Keep
that directory beside large benchmark runs so later reports can attribute which
knowledge layer was active.

`observe_run_diagnostics` is the main loop-debugging interface. It reads
`run_summary.json` / benchmark summaries and exports:

- `observation_rows.json`
- `observation_rows.csv`
- `observation_summary.json`
- `observation_summary.md`

The summary reports failure families, selected skills, selected lessons, stop
reasons, eligible lesson attempts, eligible skill attempts, accepted attempts,
runtime success, and offline success when present. Successful attempts should
not select reflection lessons; provider/runtime errors should be classified as
infrastructure blockers instead of semantic table failures.

For cache-friendly local Anthropic-compatible runs, keep the model/system route
stable and set a stable prompt cache key:

```bash
set DF_PROCESSING_SDK_PROMPT_CACHE_KEY=dataflow-processing-sdk-main
set DF_PROCESSING_SDK_PROVIDER_TIMEOUT_SEC=120
set DF_PROCESSING_SDK_PROVIDER_RETRIES=2
set DF_PROCESSING_SDK_PROVIDER_RETRY_DELAY_SEC=3
set DF_PROCESSING_SDK_PREPASS_REQUIRED=0
set DF_PROCESSING_SDK_THINKING=0
```

Provider configuration is resolved in this order:

- API key: `DF_LAB_API_KEY`, `DF_API_KEY`, `ANTHROPIC_API_KEY`,
  `ANTHROPIC_AUTH_TOKEN`, `OPENAI_API_KEY`, then an explicitly configured
  `DF_API_KEY_FILE`.
- Base URL: `DF_LAB_API_URL`, `DF_API_URL`, `ANTHROPIC_BASE_URL`, then
  `OPENAI_BASE_URL`.

`DF_API_KEY_FILE` may point to a plain text file whose first line is the key, or
to a JSON file containing `DF_LAB_API_KEY`, `DF_API_KEY`,
`ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`, `OPENAI_API_KEY`, `api_key`, or
`key`.
`DF_PROCESSING_SDK_USE_CODEX_AUTH=1` can be used for local-only debugging when
`~/.codex/auth.json` contains a real API key. OAuth access/refresh tokens are
not treated as provider API keys.

The SDK route always exports the resolved key to the Anthropic-compatible client
environment internally, and provider readiness reports only record whether a key
was present plus the source variable name. They do not write the secret value.
For external lab endpoints such as `claude-opus-4-6`, prefer `DF_API_KEY_FILE`
or a shell-local `DF_LAB_API_KEY`; do not pass provider keys through CLI flags,
URLs, annotations, generated prompts, or committed files.

Provider failures are treated as infrastructure failures. Timeout / 429 / 503 /
rate-limit style errors are retried with bounded backoff. Explicit subagent
prepasses degrade by default, so a specialist prepass outage does not block the
main orchestrator. Set `DF_PROCESSING_SDK_PREPASS_REQUIRED=1` only when you want
strict prepass failure behavior for debugging.

## Behavior Guarantee

This project preserves the current execution chain and exposes it in a clearer
structure so future refactors can replace one layer at a time without losing the
known route.

The preservation targets for the current branch are:

- RITBench90: keep the replay/ambiguity upper checkpoint in view, with
  `73/90` as the online-plus-replay protection line and `75/90` as the stretch
  online conversion target.
- SpreadsheetBench400: keep `356/400 = 89.00%` route-union / online accepted
  artifact capability from regressing.

Future large runs should report attempt-1 online success, <=2-attempt online
success, replay-to-online conversion, false accept, lesson hit rate, reflection
repair success, token usage, cached tokens, and cost.

## Online Lesson Ablation

Use the paired fresh-online ablation runner to prove whether the experience
memory layer helps on the same task slice. It runs the existing benchmark smoke
runner twice:

- `full_memory`: internalized principles, skills, lesson bank, and hygiene memory
  are enabled.
- `no_experience_memory`: internalized principles, skills, and lesson bank are
  disabled while deterministic hygiene remains enabled.

Dry-run the exact commands before spending tokens:

```bash
python -m processing_sdk_cc.bench.run_online_lesson_ablation \
  --dataset ritbench \
  --tasks T015 T034 \
  --model claude-sonnet-4-6 \
  --base-url http://127.0.0.1:18080 \
  --output-root runs/online_lesson_ablation_dryrun \
  --dry-run
```

Fresh online run:

```bash
set DF_API_KEY=<anthropic-compatible-key>
set DF_API_URL=http://127.0.0.1:18080
python -m processing_sdk_cc.bench.run_online_lesson_ablation \
  --dataset ritbench \
  --tasks T015 T034 \
  --model claude-sonnet-4-6 \
  --output-root runs/online_lesson_ablation_rit_probe \
  --repair-rounds 1 \
  --max-workers 1 \
  --resume
```

The runner always passes `--fresh-online`, so replay libraries cannot affect
the result. It writes:

- `online_lesson_ablation_run.json/md`
- `provider_preflight.json` when a live provider probe is attempted
- paired `analysis/online_ablation_report.json/md`
- per-variant benchmark summaries and transcripts
- token/cache/cost proxy aggregated from `sdk_usage`

`--resume` skips a variant when its dataset `summary.json` already exists, so
interrupted runs can be restarted without paying for completed slices again.
By default, non-dry runs first send a tiny Anthropic-compatible preflight to the
same `base_url/model`. A 502/503/rate-limit failure stops before benchmark
execution and is recorded as provider infrastructure failure rather than Agent
accuracy failure. Use `--skip-provider-preflight` only when another monitor has
already proven the provider is healthy.

This is the preferred evidence for claims like "lesson replay improved online
generation". Replay checkpoints and health gates protect known capability;
online lesson ablation measures fresh generation lift.

## Replay-To-Online Conversion Plan

When provider quota is unavailable, build the next online batches without
calling a model:

```bash
python -m processing_sdk_cc.bench.build_online_conversion_plan \
  --dataset spreadsheetbench \
  --dataset-root ../Dataflow-Table/data/SpreadsheetBench_verified_400_public \
  --replay-summary runs/replay_only_spreadsheet400_reverify_20260627/spreadsheetbench/summary.json \
  --online-summary runs/fresh_online_spreadsheet400_full_low_norepair_20260624/spreadsheetbench/summary.json \
  --output-dir runs/online_conversion_plan_spreadsheet400_<tag> \
  --batch-size 8
```

The plan selects tasks that are protected by replay/offline success but missed
by a fresh-online baseline, then groups them by public experience context:
selected skill, selected lesson, and detected operation family. It writes
candidate CSV, batch CSV, a markdown summary, and ready-to-run
`run_online_lesson_ablation` commands with stable cache keys.

Correctness exclusion uses post-finalization correctness fields such as
`offline_success`, `full_success`, or an explicit `already_online_success`.
`runtime_success` is only an execution/artifact signal and is not treated as
benchmark correctness; SpreadsheetBench runs can execute and still score wrong.

Current planning result:

- SpreadsheetBench400: `155` replay-success but fresh-online-baseline-missed
  candidates in `22` batches, dominated by `workbook_target_region_binding`
  and `workbook_formula_recalc`.
- RITBench90: `75` replay-success candidates in `17` batches, dominated by
  `groupby_pivot_grain`, `join_key_auditor`, and `sort_topk_order`.

This is a planning artifact. Fresh online lift is claimed only after the
generated batch commands run and the paired ablation analyzer reports W->C/C->W.

Before running those commands, check the plan readiness:

```bash
python -m processing_sdk_cc.bench.check_online_conversion_plan \
  --plan runs/online_conversion_plan_spreadsheet400_<tag>/online_conversion_plan.json \
  --output-dir runs/online_conversion_plan_readiness_spreadsheet400_<tag>
```

The readiness check verifies that replay-success / online-missed candidates all
have public skill or lesson hooks, that batch task coverage is exact, and that
generated commands invoke fresh online paired ablation without replay, evaluator,
or skipped-provider-preflight shortcuts. It also embeds the online-success
protection guard, so already-correct samples cannot silently enter conversion
batches.

The same protection can be audited as a standalone check:

```bash
python -m processing_sdk_cc.bench.check_online_conversion_plan_guard \
  --plan runs/online_conversion_plan_spreadsheet400_<tag>/online_conversion_plan.json \
  --output-dir runs/online_conversion_plan_guard_spreadsheet400_<tag>
```

This guard is also exercised by the SDK health gate command checks.

To execute those generated commands safely, use the batch runner:

```bash
set DF_API_KEY=<anthropic-compatible-key>
python -m processing_sdk_cc.bench.run_online_conversion_batches \
  --plan runs/online_conversion_plan_spreadsheet400_<tag>/online_conversion_plan.json \
  --output-dir runs/online_conversion_batches_spreadsheet400_<tag> \
  --max-batches 2 \
  --provider-retries 1 \
  --provider-retry-delay-sec 3 \
  --max-provider-failures 1
```

Operational behavior:

- `--dry-run` expands plan batches without calling the provider.
- Plan readiness is checked by default before execution; use
  `--no-require-readiness` only for debugging malformed plans.
- Valid existing batch results are reused by default, so interrupted runs do
  not pay again for comparable completed slices.
- Provider failures such as 502/503/rate-limit are retried only within the
  configured bound, then the runner stops at `--max-provider-failures`.
- Correct-to-wrong regressions stop the schedule by default
  (`--max-c-to-w 0`), so lesson replay cannot silently trade away known-good
  behavior for a higher net score.
- Provider failures produce zero task-level accuracy claims and zero token
  usage in the aggregate report.
- Fresh online improvement is accepted only from comparable paired batches:
  `full_memory` vs `no_experience_memory`, with W->C, C->W, and cost/cache
  reported in `online_conversion_batch_runner.json/md`.

This runner is the bridge from protected replay success to fresh online
evidence. It is intentionally conservative about provider instability, while
the task-level generation path remains aggressive once the provider is healthy.

To inspect progress across all planned batches without calling a model:

```bash
python -m processing_sdk_cc.bench.summarize_online_conversion_progress \
  --plan runs/online_conversion_plan_spreadsheet400_<tag>/online_conversion_plan.json \
  --output-dir runs/online_conversion_progress_spreadsheet400_<tag>
```

The progress report separates `not_started`, `provider_failed`, `regression`,
`comparable_done`, and `invalid_result` batches, and aggregates W->C, C->W,
token/cache/cost, and net lift. Use it before resuming large runs so completed,
provider-blocked, or regressive batches are not confused with stable Agent
improvement.

It also emits group summaries keyed by skill or lesson group, so the next
internalization pass can promote groups with stable W->C and freeze groups with
C->W or poor cost/lift behavior.

The same report now emits `next_recommended_batches` and a ready-to-run
`next_runner_command`. By default the recommendation skips provider-failed,
regressive, and completed batches, then round-robins across skill/lesson groups
instead of spending the whole budget on one error family. Use
`--include-provider-failed` only after the provider has been verified healthy.

For longer resumed runs, use the cycle runner. It repeatedly reads the progress
recommendation, runs the next batch set, recomputes progress, and stops on
provider failure or any C->W regression:

```bash
python -m processing_sdk_cc.bench.check_provider_ready \
  --model claude-sonnet-4-6 \
  --output-dir runs/provider_ready_check_<tag>
```

```bash
python -m processing_sdk_cc.bench.run_online_conversion_cycle \
  --plan runs/online_conversion_plan_spreadsheet400_<tag>/online_conversion_plan.json \
  --output-dir runs/online_conversion_cycle_spreadsheet400_<tag> \
  --effectiveness-policy runs/online_conversion_effectiveness_spreadsheet400_<tag>/online_conversion_effectiveness.json \
  --model claude-sonnet-4-6 \
  --cycles 3 \
  --batch-limit 4 \
  --provider-retries 1 \
  --provider-retry-delay-sec 3 \
  --max-provider-failures 1 \
  --max-c-to-w 0
```

Use `--dry-run` first to verify the exact batch order and task count without
calling the provider.

The cycle runner also performs its own tiny provider preflight before executing
the first batch. If the key/model/base URL is not ready, it stops with
`provider_preflight_failed` and `executed_count=0`. Use
`--skip-cycle-provider-preflight` only when an external monitor has just proven
the provider healthy.

When `--effectiveness-policy` is provided, groups marked `freeze` or `rework`
are skipped by default. This turns C->W and low-lift evidence into a scheduling
guard instead of a note in a report. Use `--allow-blocked-groups` only for a
manual recheck run.
The policy must match the current dataset and only reference groups present in
the current conversion plan. Partial coverage is allowed, so a fresh policy can
start with only the groups that already have enough evidence.

After progress is generated, classify which lesson/skill groups are safe to
continue, retry after provider recovery, promote, rework, or freeze:

```bash
python -m processing_sdk_cc.bench.analyze_online_conversion_effectiveness \
  --progress runs/online_conversion_progress_spreadsheet400_<tag>/online_conversion_progress.json \
  --output-dir runs/online_conversion_effectiveness_spreadsheet400_<tag>
```

This is a read-only promotion report over finalized progress summaries. It does
not inspect generated code or evaluator data; it exists to keep lesson replay
from turning into untracked patch accumulation.

To run the full supervised loop in one command, use:

```bash
python -m processing_sdk_cc.bench.run_online_conversion_supervisor \
  --plan runs/online_conversion_plan_spreadsheet400_<tag>/online_conversion_plan.json \
  --output-dir runs/online_conversion_supervisor_spreadsheet400_<tag> \
  --model claude-sonnet-4-6 \
  --cycles 3 \
  --batch-limit 4 \
  --provider-retries 1 \
  --provider-retry-delay-sec 3 \
  --max-provider-failures 1 \
  --max-c-to-w 0 \
  --auto-retry-provider-failed-when-ready
```

The supervisor writes initial progress, initial effectiveness, cycle execution,
final progress, and final effectiveness reports. It is the preferred entry for
long online resume sessions because the next cycle always uses the latest
effectiveness policy.
`--auto-retry-provider-failed-when-ready` performs a tiny provider preflight; if
the provider is ready, previous `provider_failed` batches are eligible again,
and if the provider is not ready they remain skipped.

Before a long resume session, generate a single readiness report:

```bash
python -m processing_sdk_cc.bench.check_online_conversion_readiness \
  --plan runs/online_conversion_plan_spreadsheet400_<tag>/online_conversion_plan.json \
  --output-dir runs/online_conversion_readiness_spreadsheet400_<tag> \
  --batch-limit 4 \
  --cycles 3 \
  --auto-retry-provider-failed-when-ready
```

By default this does not call the provider. It combines plan readiness,
progress, effectiveness decisions, selected batches, policy-skipped batches,
and ready-to-run supervisor/batch commands. Add `--probe-provider` only when
you want the report to send the tiny readiness call and decide whether the next
online run can start immediately.
