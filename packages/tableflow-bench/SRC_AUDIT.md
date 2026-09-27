# Source Audit for the 2026-08-29 Evaluation

Audit baseline: `origin/main` commit `67e4aa6678e57bcb463ee70771b32688a085e98d`.

The audit searched `src/` for `DABench`, `T2RBench`, `TeleTableBench`,
`VisEval`, `PLOTCRAFT`, `benchmark`, and `gt.csv`. No loader, gold answer,
task id, scorer, benchmark sample, or benchmark-specific routing rule for the
four benchmarks is present in product code.

Generic references that remain are product-compatible:

- `tableflow/analysis/utils/data_reader.py` accepts the generic historical
  `<flag>/output/*` folder shape.
- `tableflow/core/config.py` documents isolated settings for benchmark runs.
- `tableflow/core/openai_anthropic_proxy.py` exposes request-trace reset/drain
  helpers used for sequential accounting.
- Processing uses `gt.csv` as its public default artifact name and explicitly
  rejects benchmark answers, evaluator feedback, and task-specific constants.

One core compatibility fix is included in this evaluation branch:
`tableflow/visualization/conversation.py` now passes `tools=[]` and `skills=[]`
to `ClaudeAgentOptions`. With Claude Code 2.1.251, `allowed_tools=[]` does not
disable tool availability; the model auto-invoked the bundled `dataviz` skill,
consumed the planner's only turn, and returned `error_max_turns`. The new SDK
arguments express the planner's existing no-tools contract and restore the
public visualization module. A package regression test verifies the options.

All other new benchmark loaders, materializers, retry logic, CLI adapters,
scorers, cost accounting, data download code, and reporting live under
`packages/tableflow-bench`. No benchmark dataset is tracked by Git.

## 2026-09-21 Analysis Correctness Follow-up

The following general product corrections are additional to the original
audit above:

- `analysis/agents/orchestrator.py` records runtime result subtype, error flag
  and API status without inferring them from answer text. It normalizes both
  list and dict content blocks before parsing evidence. Failed tool responses
  produce failure events and separate `tool_errors`, not verified evidence.
- `analysis/insight_entry.py` preserves those runtime fields and tool errors
  in result artifacts, including merged recovery attempts.

The global tool-attempt cap still counts unsuccessful attempts, preventing
unbounded retries. No task IDs, benchmark labels or scoring logic are added
to the core. The new behavior is covered by outcome propagation and real
hook tests under `packages/tableflow-bench/analysis/tests`.

## 2026-09-21 Analysis Data Session Follow-up

- Added strict `core.read_table` with explicit encoding, delimiter, sheet and
  header selection, source metadata, CSV record validation and no skipped
  malformed rows. Legacy `load_table` consumers keep their existing behavior.
- Added `core.list_sheets` and enabled its MCP tool in config, route and
  source-agent tool lists. Declared `xlrd` for product `.xls` support.
- Added per-MCP-server dataset snapshots and immutable filtered/projected
  views. The orchestrator passes the analysis folder as the workspace root.
- Tabular tools accept file paths or session-local dataset handles. They
  aggregate the complete snapshot even when the displayed preview is bounded.
  Unknown columns fail explicitly; read parameters/filter lineage are saved.
- Tool error flags now include the SDK's `is_error` spelling, verified through
  the actual MCP transport. Evidence truncation preserves structured source
  and handle metadata instead of clipping JSON into an invalid string.
- Kept full numeric precision in Analysis means/correlation results, corrected
  string false sorting and same-column group counts, and added TSV discovery.

All changes are general Analysis/data access corrections, not benchmark
exceptions. No unrestricted Python execution was introduced. Container
execution verification is blocked locally: Docker has no reachable daemon
and creating user/mount/network namespaces is not permitted.

## 2026-09-22 Opt-in Analysis Execution

- Added `analysis/tools/executor.py` and container-only `sandbox_worker.py`.
  The runtime consumes only selected session dataset snapshots, creates a
  resource-constrained Docker container and records code/input hashes and
  outputs. Generated code is never executed by a host fallback.
- Added explicit image configuration to `RunConfig`/`InsightEntry`; the
  orchestrator verifies readiness before advertising the execution tool.
  Source subagents receive the tool only when enabled. Default behavior is
  unchanged without an image configuration.
- MCP execution returns compact metrics and traceback failures; existing
  evidence hooks and global tool-attempt limits still apply.
- Local tests verify policy construction and controller behavior. Actual
  container isolation/end-to-end model validation remains pending because
  this host has no reachable Docker daemon; see `sandbox/README.md`.

These are product capabilities, not benchmark-specific instructions. No
benchmark questions, labels or dataset-specific rules enter the core.

## 2026-09-22 Explicit Local Execution Probe

- Added `local_executor.py`, selected only by explicit `execution_backend="local"`
  or `INSIGHT_EXECUTION_BACKEND=local`. Docker never falls back to host execution.
  Default execution remains disabled when neither image nor backend is configured.
- The shared worker can run in a fresh local process with resource limits and a
  credential-free environment. This is not filesystem/network isolation and is
  explicitly documented as unsuitable for untrusted multi-tenant execution.
- Updated effective orchestrator/subagent tool configuration and runtime
  provenance to distinguish disabled/local/Docker. Existing route, evidence,
  turn and execution-call budgets remain unchanged.
- Process cleanup now kills the started process group, including ordinary
  descendant processes, rather than just its immediate leader.
- All DABench sampling, historical comparison and model selection stay in
  `packages/tableflow-bench/scripts/dabench_execution_probe.py`, not core code.
  Initial API work was blocked by a 401 response. The user subsequently
  authorized ZCLOUD-first/ONEAPI-fallback selection in the benchmark script;
  gateway identity is pinned per run and secrets are not written to manifests.
  The completed ONEAPI probe has 50 valid trials and 54% strict accuracy;
  historical comparator means remain higher (see ANALYSIS_REPAIR_PROGRESS.md).

## 2026-09-22 Answer Format Contract

- The only new src change is in `analysis/prompts/system_prompts.py`: explicit
  user output syntax takes precedence over default Markdown, and the `answer`
  schema describes complete literal output with explanations in other fields.
  This resolves a general product instruction conflict, not a benchmark-specific
  prompt. No tasks, expected values, or label extraction enter product code.
- Versioned scoring normalization, regression tests, frozen two-cohort sampling,
  historical rescoring and cost/time accounting remain under packages.
- New runtime requests are logged by a scoped benchmark observer with only
  selected usage fields/status/timing/model. Prompts, headers and secrets are
  not logged. The SDK gateway/proxy implementation is unchanged.
- 100 new trials completed; observed v3 accuracies are 88% on the repeated 50
  and 72% on a disjoint 50, with historical comparators rescored identically.
  All efficiency and billing limitations are recorded in the report.

## 2026-09-22 Execution Reliability

- `sandbox_worker.py` normalizes NumPy scalar/array and pandas Series results.
  Nonfinite/missing values become null with warning metadata; typed entry lists
  preserve non-string dictionary keys without collisions. Unsupported objects,
  cycles, depth/item and output limits still fail explicitly. Both executors
  propagate normalization metadata to the model.
- `snapshots.py` and local executor use full gzip table-JSON snapshots, bounded
  at 256 MiB decoded/64 MiB compressed. Full source/view lineage, hashes, byte
  counts and rows are recorded. Docker snapshot limits are unchanged.
- Added explicit balanced/extended execution profiles to public entry/config,
  applied to both initial and upgraded routes. Extended permits more bounded
  tools/turns and six Python calls per attempt. Defaults, core task semantics,
  single-call time limits and outer max_turns enforcement remain unchanged.
- The frozen same-50 T2R rerun and report stay under packages; no benchmark
  questions/answers or dataset-specific rules enter the product code. Offline
  tests cover actual compressed large-table roundtrips before model calls.

## 2026-09-27 Efficiency-only Branch

- Branch `eval/t2r-efficiency-20260927` starts from reliability commit `a688667`.
  The user stopped the effect-round run; its branch and partial artifacts remain
  available. This branch excludes the effect-round quality module and checks.
- Explicit compact efficiency mode uses a two-string model output, a shorter
  non-redundant system prompt, and the existing local public-result normalizer.
  No question/label/task-specific core rules are introduced. All requested
  analytical content is required in the full answer, not removed to reduce cost.
- Compact MCP defaults have smaller previews while retaining full dataset
  handles, explicit user limits and all computed result data. Only exact JSON
  stdout duplicates are suppressed from model feedback; artifacts keep them.
- Agent and recovery paths share the compact contract. Route, execution, error
  budgets and T2R scoring/serializer remain unchanged. TABLE-vs-ONEAPI gateway
  differences are recorded by the independent fixed-sample benchmark script.

## 2026-09-27 Scoped Compact Execution

- Adds a generic optional prepare_analysis MCP tool that applies explicit
  filters to actual full frames, records declared population/question facets,
  and returns exact retained rows plus bounded category inventories.
- Adds scope metadata to session datasets and propagates it to derived views;
  scoped Python runs require declared inputs. Scope is agent-declared, NOT a
  claim that user intent or category semantics were independently verified.
- The opt-in mode is exposed through config/public entry and effective
  orchestrator/subagent tool menus. Compact final schema, execution budgets,
  scoring and serializer remain unchanged; default scope mode is off.
- Product code has no benchmark-specific geography, category labels or task
  IDs. Known EV/diet regression checks live only in the benchmark runner under
  packages and are performed offline before the same-50 paid run.
