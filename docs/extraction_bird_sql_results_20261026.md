# Fresh BIRD-SQL Comparison: Closed Diagnostic

## Result

The current frozen Extraction profile did **not improve accuracy** over the
saved 52-profile on the 31 common-valid BIRD-SQL questions: both passed 16/31
(51.6%). Fifteen passes are shared; each version has one exclusive pass.
This is a fixed diagnostic sample, not the full 1,534-question benchmark and
not comparable to historical BIRD-Interact P1/P2/reward.

| Version | Scheduled jobs | Valid outcomes | SQLite EX | Exact delivered-table matches | Valid-task mean / median |
| --- | ---: | ---: | ---: | ---: | ---: |
| Saved 52-profile | 33 | 33 | 16/33 (48.5%) | 16/33 | 76.15 / 49.12 s |
| Current frozen profile | 33 | 31 | 16/31 (51.6%) | 16/31 | 51.88 / 29.80 s |

Different denominators in this table are not evidence of improvement. Use the
31 common-valid pairs above. On those same pairs, mean elapsed time was 78.44 s
for the control and 51.88 s for current; separate request windows and variable
network response times prevent attributing that difference to code alone.

All 33 paired first-generation request snapshots have identical payload hashes,
verified against saved files. Hence this test gives no evidence that the new
project-level worklist/context features improve first-pass BIRD SQL generation.
Subsequent repair can still differ, and single responses need not be deterministic.

## Quality and Accounting Audit

All 66 jobs were attempted, with 72 real request starts and 72 terminal receipts.
No unmatched request IDs, duplicate IDs or malformed ledger rows were found.
Seventy receipts have known usage; two transport errors have unknown usage:

- Current question 94: 600-second response read timeout, no final task record.
- Current question 1472: connection failure during repair; final Entry outcome
  is unsuccessful. Its last SQL independently passes SQLite EX, but this is not
  an effective successful extraction and is excluded from the quality comparison.

The unfiltered diagnostic contains 17 raw SQL passes in current. Reporting that
as 17 successful tasks would be incorrect. Raw records and the pre-audit report
are preserved; the audit does not replace predictions or rescore failed jobs as
correct. No task was retried after its real model attempt.

Observed account movement for this complete paired run was **$0.507564**.
The closing balance receipt was **$170.015488**. This is an account observation,
not a reconciled invoice; unknown usage is not assumed to cost zero.

| Version | Request starts / receipts | Known input tokens | Known output tokens | Cached input tokens |
| --- | ---: | ---: | ---: | ---: |
| Control | 34 / 34 | 332,617 | 7,329 | 114,534 |
| Current | 38 / 38 | 382,236 | 8,429 | 120,413 |

## Actionable Findings

Source-value grounding, output shape, semantic aggregation and numeric execution
are distinct issues; not every failure is a timeout. Examples and evidence are
in `extraction_bird_failure_progress_20261026.md`.

One real validation bug was reproduced: a source note saying the first four
strings of a date encode the year became an enforced four-row output cap. The
current production parser now treats string/sub-string units like existing
character/digit units, instead of deriving a hard row cap. Explicit entity caps
remain enforced. This is a generic validation fix, not a hidden-answer patch.
It was made **after** the frozen run and does not alter its scores. The relevant
regression and BIRD harness suite passed 103 tests.

A query-relevant source-value context prototype has 11 passing offline tests,
adds no model request, and uses at most 656 context characters in this 33-task
sample. It is not yet enabled by default or measured as an accuracy improvement.

## Spider Follow-Up

The related-calculation F1 pair also closed: both versions submitted but scored
zero; control used nine calls and the context version ten. All 19 calls have
known-usage terminal receipts. Observed account movement was **$0.222854**.
It improved local source choices (grid for pole positions and position_order for
finishes), but did not solve the complete task, so it does not raise the closed
62-task score of 18/62 (29.0%).

The next isolated hypothesis is same-input ordering examples: the original
public project already contains ranking SQL over the very same upstream model.
The earlier metric-overlap retriever omitted these short three-column examples.
A separate, bounded retriever now matches physical input lineage and an exposed
ranking window, abstains when provided tie conventions conflict, and never
copies target SQL or chooses a metric automatically. A subsequent real F1 pair
scored control 0 / ordering-context 1 with nine requests in each arm and
$0.209370 observed account movement. This positive mechanism result is recorded
in `extraction_ordering_context_pair_20261026.md`; it is not added to the closed
62-task score or presented as a whole-cohort accuracy gain.

## Reproduction

- Run: `runs/bird_sql_20261026/source_pair_r2`.
- Audited summary: `readout.json` and `readout.md`.
- Pre-audit diagnostics: `readout_before_infra_audit.json` and `.md`.
- Raw immutable results, request payload snapshots and per-attempt ledgers:
  `trials/<version>/<question_id>/`.
- Original source/runtime archive, coordinator-only revision archives and plan:
  files in the run root. Grading inputs never enter model requests.
- Offline failure and identical-request audit: `failure_observations.json`.
- Value-context coverage: `value_context_coverage.json`.
- Spider pair: `runs/spider33_20261026/f1001_calculation_context_pair_r2`.
