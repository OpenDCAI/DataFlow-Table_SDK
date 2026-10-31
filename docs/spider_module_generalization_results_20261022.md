# Spider2-DBT: Extraction Module Generalization Evaluation

## Result

The main sweep and one bounded infrastructure-recovery pass have ended. The
new module shows a small positive difference, not a demonstrated stable
generalization gain. No further paid attempts are scheduled.

On October 22, 2026 (Hong Kong time), the user explicitly accepted closure on
the 62 valid paired tasks, retaining ATP Tour as unscored and declining further
evaluation-token consumption. The experiment is closed with this disclosed
limitation, not represented as a fully scored benchmark.

This is a fresh paired comparison of the frozen HDRBench 46/60 baseline and
52/60 enhanced module, not a reuse of historical Our/Claude Code/Codex scores.
The official 68-task manifest has 67 locally source-available tasks. Four have
unusable gold resources, and ATP Tour hit the same local watchdog in both
profiles. The comparison therefore covers 62 valid task pairs; it is not a
claim of 67 scored pairs or a fully scored benchmark.

| Metric, same 62 tasks | Baseline | Enhanced |
| --- | ---: | ---: |
| Officially correct | 14/62 (22.6%) | 16/62 (25.8%) |
| Submitted candidate | 55 | 56 |
| Submitted but incorrect | 41 | 40 |
| No submission, valid agent failure | 7 | 6 |
| Mean task latency | 375.48 s | 345.26 s |
| P50 / P90 latency | 310.04 / 735.63 s | 253.81 / 680.09 s |
| Mean actual model requests | 15.44 | 15.10 |
| Input tokens | 17,675,343 | 18,516,391 |
| Output tokens | 845,778 | 812,386 |
| Cached input, already included above | 892,647 | 660,753 |

Both versions pass 11 tasks. Enhanced alone passes 5, baseline alone passes 3,
and both fail 43. The net gain is 2 tasks, or 3.23 percentage points. Mean
latency falls about 8.0%, while input tokens rise about 4.8%; different cache
reuse prevents a claim of dollar savings. There is one run per version, not
three repeats, and no causal attribution or significance claim is made.

Enhanced-only passes: activity001, google_play002, hive001, shopify002, tickit002.
Baseline-only passes: marketo001, quickbooks003, xero001.

## Protocol and Verification

Both profiles use claude-sonnet-5 through the same authorized gateway, the
public ExtractionEntry API, isolated DBT workspaces and the unchanged official
DuckDB matcher. The common limit is 20 actual upstream model requests shared
between project planning, native SQL generation and repair. There is no grace;
native SQL output allowance is 8192, request timeout 180 s, scorer protection
600 s and process watchdog 1800 s. Scheduling uses up to four isolated jobs.
Raw-source exports are losslessly round-trip checked, and model SQL is mapped
back to physical project relations. Gold metadata is confined to offline gates
and scoring, not passed to the agent.

Offline audits cover 129 preserved result summaries, including superseded
infrastructure failures: zero provenance, SQL-artifact or budget violations.
All 134 paid-trial configurations still match the seven runtime-file hashes.
Every one of the 124 selected valid records reached its intended frozen module.
The focused adapter/context/queue/recovery suite passes 57 tests. These checks
validate adaptation; they are not themselves evidence of task correctness.

All 313 selected module invocations have explicit public semantic documentation.
Neither profile records an accepted zero-model-call SQL edit. Consequently the
experiment does not isolate benefits of the new local semantic repair rules;
prompt effects and ordinary generation variation remain possible explanations.

## Gaps, Errors and Accounting

airbnb002, biketheft001 and google_ads001 lack gold files; chinook001 gold lacks
a required dim_customer table. Paid work is blocked for these resource failures.
ATP Tour has 61 exposed source tables and both profiles reached the 1800 s
watchdog without final candidates. Its completed HTTP waits total about 463 s
for baseline and 351 s for enhanced; the remainder includes local preparation,
execution and process overhead, not measured gateway latency. This pair remains unscored and is not silently
converted into two wrong answers. The user declined additional ATP testing at
closure; no further paid attempts are scheduled.

A subsequent network-denied, zero-model-call preparation probe exported the
61 ATP sources in 25.91 s, with zero round-trip mismatches. These contain 2768
columns, permitting up to 3,763,602 cross-table column pairs before filtering.
The 120 s diagnostic deadline captured the frozen baseline still in
_cross_datasource_join_candidates, reached through grounded-evidence preparation,
before its first model-call boundary. That candidate-analysis function has the
same AST in both frozen versions. This identifies a common local scaling risk,
not a complete explanation of the formal 30-minute attempts: cProfile adds
overhead, and the probe used the initial public workspace rather than replaying
every later project state. Its traceback and scope are retained in
atp_offline_preparation_profile.json and atp_offline_preparation_timeout.txt.
No formal source, prompt, candidate or score was changed for this diagnosis.

All 13 selected no-submission agent failures used the step budget. Most valid
failures, however, are submitted answers rejected by the official matcher:
41 baseline and 40 enhanced. This is not primarily a failure to submit. One
inspected provider task has accurate provider identity/address columns in both
versions but wrong specialty mapping; better key coverage alone does not make
the enhanced answer correct. This is a semantic-result error, not evidence that
the source bridge changed data.

Formal attempts, including failures and superseded trajectories, record
39,359,526 input and 1,830,172 output tokens. Including adaptation pilots records
39,714,425 input and 1,854,655 output. Cached input is included in input. Seven
pilot-inclusive failed responses have unknown usage, and three started attempts
have no completion response after termination; they are not reported as free.
The separate setup connectivity probe is outside these Spider totals.

The last account snapshot at 2026-10-22 01:10:46 HKT reports 21,882,066 quota
units used and 128,117,934 available. Using the observed initial allocation of
150,000,000 units for USD300 gives approximately USD43.76 used and USD256.24
remaining for that key. This is account-level quota conversion, including setup
and pilots, not a reconstructed per-token invoice or per-version dollar price.

Raw result and usage evidence: runs/spider_generalization_20261021_teacher/
formal_combined_report.json and the three run_parts listed there. Runtime
integrity evidence: final_harness_integrity.json and *_final_audit.json.
