# Analysis Repair Progress

Updated: 2026-09-22. This records implementation status, not promised model gains.

## Local Execution Follow-up

User requested one Sonnet trial on 50 historical DABench errors, concurrency 50.
Implemented explicit non-isolated local Python execution using the existing
MCP interface, with no changes to route/evidence/turn budgets. Docker remains
optional; no automatic security downgrade occurs.

Real local-process tests cover pandas derived statistics, SciPy, sklearn,
traceback correction, timeout, credential environment filtering and full
filtered snapshots through MCP. Container isolation is a separate pending test.

The frozen sample is in `runs/dabench-local-exec-50-sonnet-20260922` (not uploaded).
143 tasks were wrong in all three historical Sonnet trials, excluding runtime
failures and ambiguous labels; SHA256 ranking with seed 20260922 selects 50.
Competitor outcomes do not influence selection. On those exact tasks, historical
three-trial exact accuracy is Our 0%, Claude Code 68.67%, Codex 74.00%.
These are selected-error-subset scores, not full-benchmark rankings.

The initial `TABLE_API_URL`/`TABLE_API_KEY` preflight returned HTTP 401.
After the user authorized alternate gateways, ZCLOUD generation preflight
failed with `URLError` (its model catalog was reachable). ONEAPI succeeded using
the API alias `Claude Sonnet 5`, returning model label `claude-sonnet-5`.
The complete 50-task run finished on ONEAPI, with 50 valid trials and no API
failure attempts. Do not rerun the completed directory. Launch command used:

```bash
python packages/tableflow-bench/scripts/dabench_execution_probe.py \
  --output runs/dabench-local-exec-50-sonnet-20260922 --gateway auto --run
```

Use `--resume` only for interrupted runs; the script checks frozen sample and
code identity. A single new trial cannot establish repeatability, and comparing
to old generations does not isolate code execution from the other SDK repairs.

Results on this fixed subset:

| Metric | New Our | Historical Our | Historical CC | Historical Codex |
| --- | ---: | ---: | ---: | ---: |
| Exact accuracy | 54.00% (27/50) | 0.00% | 68.67% | 74.00% |
| Field accuracy | 55.00% | 8.78% | 71.78% | 78.22% |
| Mean task latency | 51.63s | 81.44s | 27.19s | 28.54s |

Historical columns aggregate three trials per task; new Our has one trial.
45 tasks used Python; 55 code executions produced 50 successful outputs and
5 code errors. There were no final runtime/parse errors and no evidence hard
limit hits. Of 23 strict failures, 18 used untagged/free-form answers that the
frozen scorer did not extract; this does not prove all 18 were analytically
correct. Remaining cases include real numeric differences and quote/dictionary
format normalization issues. Scores were not changed after observing results.

New-run standardized token-cost estimate is USD 10.80816 (excluding preflight),
not verified ONEAPI billing. SDK-derived `gateway_cost_usd` must not be treated
as a measured gateway charge. Gateway/model routing and time differ from the
historical baselines, so no pure causal or full-benchmark superiority claim is
made. Detailed artifacts and report remain local under the run directory.

Validation after gateway selection support: 121 passed, 1 Docker-only test skipped.

## Completed In This Batch

- Versioned DABench named-answer scoring, order-independent field mapping,
  scalar numeric tolerance, conflict detection, partial answer accuracy,
  and explicit ambiguous-label handling. No numeric mining from prose.
- Generated report body serialization for T2R, excluding echoed questions,
  run metadata and identical paragraphs. Fixed keypoint and newline splitting.
- Explicit SDK outcome classification: structured API status is retryable;
  unproven needs_input, parse errors and empty answers count as failed trials.
- Runtime result subtype/error/API status persisted in product artifacts.
- Tool content-block normalization and separate failed-tool records. Failed
  calls no longer become verified evidence. The total attempt limit remains.
- Offline rescoring with source and code hashes, per-trial statistics,
  historical scores, source preservation, and zero new API calls.
- Resume rejects mixed scoring/protocol versions before rewriting samples.
- Preserved the previously added historical-sample intersection option.

## Validation

```bash
python -m pytest packages/tableflow-bench/analysis/tests \
  packages/tableflow-bench/visualization/tests -q
git diff --check
```

Result: 71 tests passed; whitespace checks passed.

Offline execution:

```bash
python packages/tableflow-bench/scripts/rescore_analysis.py \
  --runs runs/formal-20260829 \
  --output runs/analysis-rescore-v2-20260921-final
```

All 18 Analysis jobs / 15,039 saved trials processed. Source results and
samples verified unchanged by SHA256. Pinned DABench task 734 has repeated
answer names without group identifiers; its three trials remain in each
job, with null scores and a disclosed 768-trial scoring denominator.

The offline report is a new measurement of historical generations, not an
online run of the corrected product. Original generation errors remain;
historical fallback text cannot prove whether an API failed.

## Completed: Data Access And State Follow-up

- Strict Analysis reader with explicit encoding/delimiter/header/sheet;
  worksheet discovery, source metadata and no skipped malformed CSV records.
- Session-local dataset handles carry selected sheets and full filtered data
  between MCP calls. Separate sessions reject each other's handles.
- Bounded row previews, explicit truncation and a retained-memory/handle
  budget; full data remains available for subsequent aggregation.
- Correct SDK error flags verified through an actual MCP tool call, structured
  evidence preserved across truncation, and TSV inputs discovered correctly.
- Analysis means/correlations preserve precision, string false sorting is
  parsed correctly, and grouping/counting the same column works.

Local validation (no API calls):

| Input | Explicit selection | Read result |
|---|---|---|
| Quarterly GDP CSV | GB18030 | 10 rows, 18 columns |
| Learning poverty XLS | WDI_indicators worksheet | 9,329 rows, 8 columns |
| MTA operational CSV (45 MB) | CP1252 | 164,387 rows, 64 columns |

All three reads report zero dropped rows. This validates data access, not a
new model score. Complete analysis/visualization regression suite: 90 passed.

## Pending, In Order

1. Validate the implemented Docker Python executor on a working isolated
   execution host. The implementation and offline tests are complete; real
   container isolation and model end-to-end execution remain unverified.
2. Tool/budget factorial ablation and compact result schema, with a frozen
   evaluation contract and same-time baseline.
3. Provider bridge tracing and targeted backend changes only after a
   reproducible protocol discrepancy has been isolated.
4. Out-of-core execution for tables exceeding the current retained-memory
   budget; complex merged/header structures need separate validation.

Runtime prerequisite check: Docker client exists but cannot connect to a
daemon; `unshare --user --map-root-user --mount --net true` fails with
Operation not permitted. A working isolated execution service is needed
before generic Python can be integrated and validated safely.

## Implemented: Opt-in Python Execution (2026-09-22)

- `execute_analysis` integrates with the existing Claude Agent SDK/MCP loop.
  It takes only session-local dataset handles and generated code, preserving
  full filtered input snapshots for pandas/scipy/sklearn computations.
- Default off. An explicit immutable Docker image enables the tool only after
  daemon/image/resource checks. No host-Python fallback is implemented.
- Enforces container resource controls, non-root execution, read-only inputs,
  no network and bounded output, timeout, concurrency and per-attempt calls.
- Saves code, selected snapshots, image/hash metadata and outcomes; code
  errors return tracebacks for the next bounded correction call. Execution
  success is explicitly not independent analytical verification.
- Includes image recipe, setup/limits documentation and a no-model acceptance
  command in `scripts/check_analysis_sandbox.py` and `sandbox/README.md`.

Offline tests cover generated container commands, failed preflight, lifecycle
cleanup, timeout/output handling, call budgets, SDK tool gating, real MCP
transport integration (with mocked Docker), and fixed trusted worker code
for derived columns, sample standard deviation, Shapiro and linear regression.
Untrusted isolation tests execute only with `TABLEFLOW_TEST_SANDBOX_IMAGE` set
and a functioning local Docker daemon. They are skipped on this machine.
Full local regression suite: 111 passed, 1 real-container test skipped.

No new paid generation or live container benchmark has been run. The image
recipe has not been built here. Runtime readiness is recorded as false in
`runs/analysis-sandbox-check-20260922/preflight.json`. Core changes are described
in `SRC_AUDIT.md`; datasets and result artifacts stay out of the code PR.
