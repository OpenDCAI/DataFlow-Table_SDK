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
