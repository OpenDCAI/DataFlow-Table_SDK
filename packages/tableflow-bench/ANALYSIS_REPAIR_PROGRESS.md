# Analysis Repair Progress

Updated: 2026-09-22. This records implementation status, not promised model gains.

## 2026-09-29 Pure Efficiency DABench Full Run

User requested the exact pure efficiency version, not the later scope/refinement
versions. Evaluated product commit5e62d55 from a separate clean detached worktree;
the driver6906f60 explicitly loads both SDK and benchmark modules from there.
No compatible DABench trials existed, so all257 were run once. Existing older
results are comparison-only. No T2R evaluation was started.

| Same257 Tasks | Accuracy | Mean Time | Estimated USD/Trial |
| --- | ---: | ---: | ---: |
| Prior full-output optimized Our | 85.94% | 42.27s | 0.208365 |
| Pure efficiency5e62d55 | 73.44% | 32.35s | 0.101903 |
| Historical CC (3 trials) | 70.96% | 29.87s | 0.150827 |
| Historical Codex (3 trials) | 79.30% | 30.36s | 0.092399 |

Sonnet, TABLE, compact/extended/local, max_turns40, concurrency50. All257 module
runs completed;188/256 scorable correct, one ambiguous label734 retained but
excluded from accuracy consistently for all agents.35 previously correct tasks
regressed and3 recovered. Multiple regression samples compute the right values
but retain label placeholders or use the wrong output syntax; no post-hoc score
fix or retry was applied. Not all failures are proven formatting-only.

Compared to full-output optimized Our: -12.50pp accuracy, -51.09% estimated cost,
-23.47% mean latency. Total estimateUSD26.189079; wall237.49s. Against historical
CC: +2.47pp and32.44% cheaper/trial but8.32% slower. Against Codex: -5.86pp,
10.29% more expensive and6.55% slower. Different gateways/epochs/configurations
mean these are observed tradeoffs, not a pure schema-only causal experiment.

846 upstream records were HTTP200; no API-failed task attempts. Actual gateway
billing absent. Evaluated source/import paths and historical data hashes checked
unchanged.62 frozen-version tests plus2 new driver tests passed.
Report/checkpoint: `runs/dabench-pure-efficiency-full-sonnet-20260929`.

## 2026-09-29 Another Disjoint Historical Low-score 50

Kept scoped product core d43bd3b unchanged. Excluded both previous cohorts
(100 unique IDs), leaving200 historical tasks. Only13 had meanAVG<0.60;
disclosed a<0.70 threshold (51 eligible), then hash-sampled50 with seed20260929,
without competitor-based selection.26 English/24 Chinese,24 share prior source
tables. Evaluated script commit a2d78e9, Sonnet once, concurrency50, same TABLE.

| Same 50 Tasks | AVG Proxy | Completion | Mean Latency | Estimate USD/Trial |
| --- | ---: | ---: | ---: | ---: |
| Historical Our (3 trials) | 58.80% | 87.33% | 164.78s | 0.369815 |
| Historical CC (3 trials) | 72.79% | 100% | 122.81s | 0.379395 |
| Historical Codex (3 trials) | 73.20% | 100% | 157.31s | 0.541595 |
| Current scoped Our (1 trial) | 69.77% | 98% | 144.78s | 0.568933 |

Improves10.98pp vs historical Our but trails CC3.01pp/Codex3.43pp. Cost is now
49.96% above CC and5.05% above Codex on these tasks; do not transfer lower-cost
claims from other cohorts. Total estimateUSD28.446636, wall370.67s. Actual gateway
billing unavailable. Input7,809,402/output334,562 tokens.374 upstream responses
(345 HTTP200,29 HTTP503), zero task-level API exclusions. No hard-limit hits.

Final failure en-89 exhausted structured-output retries and remains a valid
zero score. Recorded errors include29 missing-summary/2 missing-answer schema
errors,16 unprepared-scope execution denials and7 dimension-validation errors;
these are error events, not unique failed tasks. No valid trials retried to win.

Report/checkpoint: `runs/t2r-scope-low-new50-sonnet-20260929`.
177 tests passed,1 Docker-only skipped; code hashes unchanged during evaluation.
Low-score selection, shared tables, single trial and historical different-gateway
baselines limit causal/generalization claims. Product default scope mode stays off.

## 2026-09-27 Explicit Scope / Coverage Experiment

Added opt-in scope_mode=declared, category inventories and prepare_analysis.
The tool applies real filters and records before/after rows, original levels,
population and question facets. Python requires declared input handles; derived
views inherit metadata. Scope semantics are still agent-selected, not verified.
Compact final output, code-execution/route budgets and scorer remain unchanged.

Offline release-table checks correctly produce WA219,762 rows/39 counties/
95,150 Tesla records and retain all three diet categories. Product core has no
task-specific labels; these fixture checks live only in packages.

Actual model run at d43bd3b: same50 tasks, Sonnet once, concurrency50, same TABLE
endpoint as0e446c1. AVG64.81%→66.91% (+2.10pp), 32 improvements/18 regressions.
Completion50/50→49/50 (en-64 blank response remains a valid zero-score failure).
Excluding en-64, paired49 mean delta+3.60pp; main score still includes all50.

| Version | AVG Proxy | Mean Latency | Estimate USD/Trial |
| --- | ---: | ---: | ---: |
| Previous compact refinement | 64.81% | 93.49s | 0.217766 |
| Scoped compact | 66.91% | 122.37s | 0.314911 |
| Historical CC | 68.69% | 133.47s | 0.325708 |
| Historical Codex | 68.37% | 162.49s | 0.507747 |

Cost rose44.61% toUSD15.745557; mean latency+30.88%; input tokens+58.48%.
306 upstream HTTP200 responses, zero API-excluded trials. No actual cost field.
53 Python processes/48 successful,48 unique scope plans in execution snapshots.
11 dimension-name validation errors,5 undeclared-input denials; one task hit the
tool hard limit. Added friction matters even when final execution succeeds.

Critical caveat: en-73 score57.72%→79.01% but still failed to filter State==WA;
en-59 no longer merged Vegan into Vegetarian but still omitted Vegan in report.
Do not claim the headline bad cases are solved. en-73 demonstrates proxy score
can rise despite a persistent factual-scope error. Keep mode off by default.

Report/checkpoint: `runs/t2r-scope50-sonnet-20260927`.
Source/sample hashes verified;174 tests passed,1 Docker-only skipped.

## 2026-09-27 Compact Bad-case Refinement

On the efficiency branch, reviewed actual report/execution errors: missing
subcategories, fabricated composite weights, row/entity/event denominator
confusion, inconsistent difference signs and prose arithmetic. A direct gateway
diagnostic reproduced en-64 HTTP200 with empty content and no tools; no
task-specific workaround or extra retry was implemented.

Only compact prompt guidance changed in the product. Kept answer/summary,
execution limits, extended budget, scorer and same TABLE endpoint. Commit
`0e446c1` ran the exact efficiency50 sample, Sonnet once, concurrency50.

| Metric | Efficiency Baseline | Refined Compact |
| --- | ---: | ---: |
| AVG proxy | 63.09% | 64.81% |
| Module completion | 49/50 | 50/50 |
| Mean latency | 90.16s | 93.49s |
| Standardized cost | USD10.145115 | USD10.888317 |

24 scores rose and26 fell. en-64 recovery contributes1.43pp of the total1.72pp
improvement; the other49 paired tasks improve only0.30pp on average. Subcategory
coverage improved in zh-137, while zh-159 still invents an index. Do not infer
robust gains or complete remediation from this one reused development subset.
New cost/trial USD0.217766 is33.14% below historical CC and57.11% below Codex,
but proxy score remains3.88pp/3.56pp lower. Costs are estimates, not bills.

Report/checkpoint: `runs/t2r-compact-refine50-sonnet-20260927`.
234 upstream requests (233 HTTP200,1 HTTP503), zero task-level API exclusions;
actual gateway cost field absent. Regression167 passed,1 Docker-only skipped.
Code hashes and sample identity verified unchanged during execution.

## 2026-09-27 Efficiency Round On Reliability Baseline

At the user's request, stopped the effect-round process group and all active
children. Retained 40 valid effect trials (30 complete, 10 needs_input); 10
unfinished tasks are cancelled/unobserved, not scored zero. Partial effect AVG
46.52% and recorded cost USD26.661219 are NOT a full 50-task result. Source and
partial artifacts remain in `runs/t2r-effect50-sonnet-20260927-table`.

Created branch `eval/t2r-efficiency-20260927` directly from `a688667`, excluding
effect-round code. New opt-in compact mode asks the model for full answer plus
one-sentence summary, using a shorter prompt and smaller default previews;
the local normalizer preserves public compatibility fields. Full datasets,
explicit limits, execution budgets and scorer remain unchanged. Only exact
structured duplicate stdout is removed from model feedback, not execution logs.

Evaluated source `5e62d55`; frozen same 50 tasks, Sonnet, one trial, concurrency
50, new TABLE gateway. Code/sample hashes unchanged throughout the run.

| Metric | Previous Reliability | Efficiency Round |
| --- | ---: | ---: |
| AVG local proxy | 64.88% | 63.09% |
| Module completion | 50/50 | 49/50 |
| Mean successful-task latency | 125.19s | 90.16s |
| P95 latency | 189.48s | 158.80s |
| Standardized cost estimate | USD22.895124 | USD10.145115 |
| Input tokens | 5,987,978 | 2,329,350 |
| Output tokens | 328,746 | 210,471 |

Cost -55.69%, mean latency -27.98%, AVG -1.79pp. On the same 49 successful
tasks, old/new AVG is 65.33%/64.38%, so the decline is not only the en-64 zero.
The en-64 result had no usable structured answer and is counted as a valid
needs_input failure, despite SDK status success. 19 task scores rose, 31 fell.
221 upstream requests: 218 HTTP200 and 3 HTTP503, no task-level API-excluded
attempts. All requests lacked usage.cost; platform billing is unknown, not zero.
Different gateways and non-contemporaneous trials limit causal attribution.
This is a promising efficiency tradeoff, NOT verified quality-neutral savings.

Report/checkpoint: `runs/t2r-efficiency50-sonnet-20260927/report.md` and
`CHECKPOINT.md`. Regression: 165 passed, 1 Docker-only test skipped.

## Same-50 T2R Execution Reliability Rerun

Implemented three generic product changes and reran the EXACT preceding 50
tasks (sample bytes identical), Sonnet/ONEAPI, one trial each, concurrency 50.
Scorer unchanged. The intervention is bundled, not a separate ablation of each
change. Default budgets remain balanced; this run explicitly enables extended.

- Normalize NumPy results; preserve nonfinite values as null with warnings,
  not zero. Preserve tuple/numeric keys in typed key/value entry lists.
- Compress full local snapshots (256 MiB decoded / 64 MiB compressed), with
  source/view/hash/row provenance. Offline checks verified all 275,644 and
  220,225 rows of the previously oversized tables survived a real process run.
- Bounded extended tools/turns and six Python calls per analysis attempt.
  Single execution wall limit remains 60s and outer turns are capped at 40.

| Same 50 Tasks | AVG Proxy | Completion | Mean Time | Estimated USD / Trial |
| --- | ---: | ---: | ---: | ---: |
| Previous optimized Our | 62.70% | 98.00% | 134.12s | 0.527075 |
| Reliability-optimized Our | 64.88% | 100.00% | 125.19s | 0.457902 |
| Historical CC | 68.69% | 100.00% | 133.47s | 0.325708 |
| Historical Codex | 68.37% | 100.00% | 162.49s | 0.507747 |

AVG improves 2.18pp, with 29 task scores improving and 21 declining. Estimated
cost is USD 22.895124 (-13.12%); normal-completion mean latency -6.66%; wall time
268.44s. Zero API-failed attempts. Observed AVG still trails CC/Codex and is not
official factual accuracy. Prior en-38 needs_input recovered to completed.

Python: 100 calls, 95 successes, 5 failures (3 KeyErrors, 1 missing result,
1 decoded snapshot size limit). Previous run had 95 calls/66 successes/29
failures. NaN/Infinity serialization failures fell from 20 to 0; metadata
records 85 nonfinite values, 571 NumPy scalars and 55 typed-key mappings.
Evidence hard-limit tasks fell from 9 to 0, soft-limit tasks from 18 to 1.
All three previously blocked large-table tasks now execute successfully;
en-113 still exceeds 256 MiB on one attempt. Do not claim all size limits solved.

Report: `runs/t2r-reliability50-sonnet-20260922/report.md`.
Runner: `scripts/t2r_reliability_probe.py`. Frozen code hashes matched at run
completion. Afterward, a defensive duplicate-Series-index rejection was added
to prevent to_dict from silently dropping values; it has unit coverage but is
not included in the measured model-run gains. No paid rerun was performed for
this guard; execution provenance retains the evaluated worker hash.

Final offline regression: 161 passed, 1 Docker-only test skipped.

## T2RBench Low-score Probe

Ran 50 frozen tasks on optimized Our Analysis, Sonnet/ONEAPI, one trial each,
concurrency 50. No product/scoring changes in this batch. T2R's current local
proxy has no binary correctness labels: selection is historical Our three-trial
mean AVG < 0.60, then SHA256(seed:task_id) sampling, seed 20260924. There were
64 eligible tasks; selected 26 English and 24 Chinese without competitor-based
selection. The selected historical Our trials had 40 runtime failures out of 150.

| Same 50 Tasks | AVG Proxy | Completion | Mean Time | Estimated USD / Trial |
| --- | ---: | ---: | ---: | ---: |
| Historical Our (3 trials) | 40.88% | 73.33% | 233.92s | 0.434830 |
| Historical CC (3 trials) | 68.69% | 100.00% | 133.47s | 0.325708 |
| Historical Codex (3 trials) | 68.37% | 100.00% | 162.49s | 0.507747 |
| Optimized Our (1 trial) | 62.70% | 98.00% | 134.12s | 0.527075 |

50 valid trials completed; en-38 ended needs_input and remains a zero-score
valid failure, not retried. No API-failed attempts. AVG improves by 21.82pp
relative to historical Our but remains below both competitors. Per-task change:
34 improve and 16 decline. Standardized estimated cost USD 26.353737; wall time
325.84s. Gateway usage.cost is recorded separately with unverified currency.

48 tasks used Python: 95 executions, 66 success, 29 errors. Errors include
NaN/Infinity (20), numpy/tuple JSON types (3), missing result assignment (3),
and 64 MiB input snapshot limits (3, not timeouts). Nine tasks hit evidence hard
limits. These are diagnostic signals, not proven causes of every score loss.

Fixed-first-three sample audit finds both proxy limitations (percent vs fraction,
precision and keypoint coverage) and real report contradictions despite high
scores. AVG/NAC/ICC/GEC are local proxy metrics, NOT official factual accuracy.
The selected-error sample, regression to the mean, different gateway/time, and
single new trial limit causal/generalization claims. No post-hoc score change.

Report: `runs/t2r-low50-sonnet-20260922/report.md`.
Runner: `scripts/t2r_recovery_probe.py`.
Validation: 151 passed, 1 Docker-only test skipped; frozen code/source hashes
unchanged throughout model execution.

## Full DABench Completion

Reused exactly the 100 optimized v3 trials above and ran every remaining
release task, regardless of historical correctness. No core/scorer changes
were made. Source/code hashes stayed identical to the preceding 100-task run.
Sonnet/ONEAPI, one trial per task, concurrency 50. The new 157 tasks completed
with no runtime or API failures: 140 correct, 16 incorrect, 1 unscorable label.
Task 734 has repeated gold fields without group identifiers; all agents exclude
it from accuracy but retain its runtime/cost and coverage.

| Full 257 Tasks | Accuracy (256 Scorable) | Mean Time | Estimated USD / Trial |
| --- | ---: | ---: | ---: |
| Historical Our (3 trials) | 35.55% | 74.57s | 0.142798 |
| Historical CC (3 trials) | 70.96% | 29.87s | 0.150827 |
| Historical Codex (3 trials) | 79.30% | 30.36s | 0.092399 |
| Optimized Our (1 trial) | 85.94% (220/256) | 42.27s | 0.208365 |

New 157-task standardized cost estimate: USD 30.888783; complete 257-task
estimate including reused trials: USD 53.549757. The new batch took 169.80s
wall time; all three batches total 482.25s excluding preflight/inter-batch work.
Actual gateway billing is not established by these standardized estimates.
Observed accuracy exceeds the historical means, but latency and per-trial cost
remain higher than CC/Codex. Historical trials are non-contemporaneous and use
a different gateway; the optimized result has one trial, not a stability study.
The 50 development tasks remain part of this full release score, so the release
is not a completely unseen test set.

Report: `runs/dabench-full-v3-sonnet-20260922/report.md`.
Runner: `scripts/dabench_full_probe.py` (rejects duplicate, incomplete or changed
reuse sources; freezes the exact complement and refuses paid duplicate runs).
Validation: 149 passed, 1 Docker-only test skipped.

## Answer Format Follow-up (100 New Trials)

Completed two frozen, disjoint Sonnet cohorts with one trial per task and
concurrency 50 on ONEAPI. The first repeats the prior 50 errors; the second
selects 50 of 93 remaining all-three-wrong historical tasks under v3 scoring,
without using competitor scores. All 100 trials completed; no API-failed attempts.

Core change: the user's requested answer syntax takes precedence over default
Markdown, with matching guidance in the output schema. No benchmark labels,
task IDs, or benchmark-specific rules were added to src. Tool/turn budgets and
the local Python backend remain unchanged.

Evaluation change: `analysis-v3-structured-values` symmetrically normalizes
quoted values, dictionaries and arrays, accepts explicit standalone fields
and JSON answer blocks, and rejects conflicting values. All historical agents
and the previous Python run are rescored identically, preserving v2 scores.

| Cohort / Agent | v3 Accuracy | Mean Latency | Estimated USD / Trial |
| --- | ---: | ---: | ---: |
| Repeat 50 / Previous Python Our | 68.00% | 51.63s | 0.216163 |
| Repeat 50 / Optimized Our | 88.00% | 45.09s | 0.204952 |
| Repeat 50 / Historical CC | 68.67% | 27.19s | 0.135040 |
| Repeat 50 / Historical Codex | 74.67% | 28.54s | 0.092174 |
| Other 50 / Optimized Our | 72.00% | 51.91s | 0.248268 |
| Other 50 / Historical CC | 58.67% | 42.74s | 0.163907 |
| Other 50 / Historical Codex | 62.67% | 37.41s | 0.106620 |

The previous Our run is 54% under v2 and 68% under v3 on the SAME saved outputs;
the new run is 80% under v2 and 88% under v3. Thus scoring fixes and generation
changes are reported separately. New-run cost estimates total USD 22.660974,
excluding preflight. Batch wall times are 122.09s and 190.36s. These standardized
token costs are not verified gateway charges; raw gateway usage.cost is logged
separately without claiming a currency. Our still costs more and takes longer
than the historical CC/Codex baselines despite better observed accuracy.

Full report: `runs/dabench-format-v3-100-sonnet-20260922-final/report.md`.
Reproduction script: `scripts/dabench_format_probe.py`; do not rerun completed
output directories. Code/source hashes and samples were frozen before model
calls, and a post-run audit found no code changes during execution.

Remaining errors include placeholders copied as values, output-contract
violations, numerical-method/row-selection differences and label/representation
issues. No post-hoc score relaxation or retry-until-correct was performed.
These are single-trial historical-error subsets, not a full-benchmark ranking
or a controlled proof of each change's independent effect.

Validation: 147 passed, 1 Docker-only test skipped.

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
