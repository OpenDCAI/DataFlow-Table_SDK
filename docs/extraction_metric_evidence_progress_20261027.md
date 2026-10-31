# Extraction failure analysis and a bounded next hypothesis

## Closed evidence versus live validation

The fresh BIRD-SQL diagnostic has closed: both versions scored 16/31 on the
same valid pairs, with $0.507564 observed account movement. No accuracy gain is
established on that sample. This is not the historical BIRD-Interact metric.

The independently frozen ordering-context Spider scan has closed. Its raw
quality readout is `audited_progress.json` under
`runs/spider33_20261026/ordering_fixed62_r3_unstarted_r2`: 44 valid outcomes,
17 correct, 43 valid submissions and 18 unscored infrastructure outcomes. The
fixed denominator remains 62; 17/62 is a confirmed lower bound, not a claim
that the 18 unscored tasks were model errors. On 38 common-valid tasks, both
the previous closed profile and this profile passed 15. No gain is established.

The prior closed score remains 18/62. A targeted positive F1 pair is useful
mechanism evidence, not a replacement for the independent validation: F1 failed
in that validation even with the additional examples. No 33% claim is made.

## New completed wrong answers

All comparisons below are read-only posthoc diagnostics. Their reference data
does not enter model prompts or the candidate implementation.

| Task | Observed difference | Diagnosis supported by evidence |
| --- | --- | --- |
| Analytics Engineering | Both output tables have 15 rows, reference 103 | Lost population or wrong join/grain. Generated fact SQL finishes with inner joins that eliminate unmatched purchase-order records. This does not prove that merely switching the join type solves the whole task. |
| Asset | Quote aggregates have 15 rows, reference 3,430; book values have 7, reference 3,185 | Generated quote SQL groups by date/ticker and constructs its key from those fields, collapsing timestamp grain. Public description says daily aggregation, but the same schema describes a ticker/timestamp key and the supplied related execution SQL groups by timestamp. This conflict needs evidence-aware reconciliation, not a hidden-answer rewrite. |
| Asana | Both row counts match; user table matches; team failure localizes to active_projects | A collection-content/serialization issue, not missing delivery. A prior task showed ordering sensitivity, but the current candidate must be checked separately before asserting the same cause. |
| F1 | All four row counts match; podium table passes; upstream pole_positions and two other ranking outputs fail | Ordering example was retrieved and generated rankings use RANK. The upstream metric still uses qualifying.position rather than the supplied analogous calculation's results.grid. One ranking failure therefore does not mean retrieval or tool execution failed. |

Artifacts are in `runs/spider33_20261026/ordering_wrong_diagnostics_r1`.
`diagnose_ordering_outputs.py` reproduces the existing official table comparison
per target and localizes failed columns. It makes no model calls and does not
change task scores.

## Offline prototype: supplied metric slices

The next hypothesis is to make already-supplied calculation evidence easier to
inspect, rather than adding another model/critic call. The prototype in
`experiments/spider33/supplied_metric_slices.py` uses static SQL lineage to
expose a requested field's calculation, intermediate aliases and explicit
source interface. It retains scope filters, joins, grouping and cutoffs; it
does not certify equivalence of entities or business definitions.

For the original public F1 project, a three-field probe recovers:

```text
pole_positions <- COUNT_IF(grid_position_order = 1) <- results.grid
fastest_laps   <- COUNT_IF(fastest_lap = 1)         <- results.rank
podiums        <- COUNT_IF(position_order BETWEEN 1 AND 3)
```

The complete probe packet contains provenance and scope information, fits in
3,369 serialized data characters and took about 0.21 seconds locally. It read
only the supplied SQL files, not databases or reference answers, and made zero
model calls. This is an evidence-format probe, not a measured accuracy gain or
a complete prompt-size comparison against the raw-SQL route.

Unknown templates, unresolved wildcards, ambiguous projections, stale hashes
and over-budget slices are rejected or explicitly omitted. A wildcard can be
resolved only using a verified explicit public input interface. Expressions
are never cut midway. File-byte hashes and normalized text hashes are kept
separately, including the CRLF-to-LF decoding case.

Fourteen offline tests pass, including actual original public SQL and a blocked
HTTP transport. `public_metric_slice_probe_r2.json` is the corrected probe;
the earlier exploratory probe is retained but is not completeness evidence.

The prototype is **not enabled in production or the ongoing frozen run**.
A real Entry integration check now passes with HTTP blocked: the indexed and
non-indexed paths each make one scripted generation call, execute through the
real module and preserve the complete original reference SQL. This is not a
paid accuracy test. `worklist_metric_index_context.py` adds only a short index
beside the original definition, not a substitute for its row-scope semantics.

The actual public F1 reference packet grows from 4,555 to 5,921 characters,
remaining within the existing 6,000-character reference budget. It retains
seven complete index entries, including pole_positions, and preserves the
entire original SQL. The local preparation took about 0.24 seconds. If an index
does not fit, whole index entries are omitted; if none fit, the original context
is used unchanged. The corrected integrated probe is
`public_metric_index_probe_r2.json`. The unbounded first index probe exceeded
the budget and was never activated.

The matched end-to-end test below did not support promotion. The prototype
remains experimental and is not installed in the fixed62 profile.

## Coordinator-only publication recovery

The first continuation stopped after Windows denied atomic replacement of
`progress.json` while a reader held it open. Its exit receipt confirms return
code 1, and OS inspection found no live evaluation workers. Both in-flight
tasks lack final summaries, so neither is called a valid model failure.

Only the queue's progress-publication function changed: a PermissionError
retries replacement at most 40 times, 50 ms apart. Permanent permission failure
still raises, and unrelated I/O errors are not hidden. Three fault-injection
tests cover transient success, bounded failure preserving the prior checkpoint,
and non-permission errors. No task or model call is retried by this function.

The second continuation selects the 24 demonstrably never-started tasks from
the stopped checkpoint. It records a coordinator-only runtime-lock revision
and keeps the original model/source/scorer hashes, original $20 account window
and two-worker scheduling. The audit now reconciles all disjoint segments,
includes all failed-call usage, and separates modeled SQL, supplied-input-only
and supplied-relation-only outcomes. Raw task records remain untouched.

## Prepared matched index test and interrupted-candidate probe

`runs/spider33_20261027/f1001_metric_index_pair_r1` now has two passing
whole-task offline preflights. Both arms have the same public inputs, real
Entry, 20-call cap, 8,192-token ceiling, calculation context and ordering
examples. The sole axis is the additional bounded field index. Both official
reference self-matches pass with zero model calls. The paid validation gate
was exercised and refused launch while the fixed62 queue remained live; no
paid marker or model attempt exists for the pair at preparation.

This is one calibration task, not a new cohort result. The prepared finite
diagnostic permits at most 40 actual calls across both arms and an observed $2
stop-dispatch. It does not automatically expand or replace a fixed62 score.

Separately, the interrupted Provider workspace retained a modified DuckDB
database and three generated model files. All three SQL files were verified
byte-for-byte against their original module artifacts; the candidate database
was copied with matching source/destination hashes. Its original 14 request
starts have 14 known-usage receipts, all within the shared20 cap. A read-only
official score of the preserved database is **0**, with no scorer error and
zero new model calls. It is stored in
`runs/spider33_20261027/provider_interrupted_candidate_probe_r1`, labelled
posthoc-only; the interrupted main outcome is not overwritten or promoted.
The probe required no SQL rewrite, dbt build or extra model allowance.

## Sequential follow-up and observed applicability

`finish_ordering_then_probe.py` is now waiting on the confirmed live main
supervisor/controller. It will launch the prepared two-arm diagnostic only
after all selected main tasks are scanned, the main exit is successful, both
processes are gone and the account has a verified closing snapshot. A missing
process handle alone is not completion. Failure, remaining queued tasks or an
unverified account closure stops the sequencer without paid dispatch. The wait
has a four-hour bound; the diagnostic has its own 70-minute outer protection
and no automatic retry. Five gate/liveness-account tests pass.

Saved request replay is recorded in
`runs/spider33_20261027/metric_index_observed_applicability_r1.json`. Each read
module-request snapshot is checked against the hash in its original completed
summary before replaying context construction. At this partial checkpoint,
three tasks would actually receive an index: Asset, F1 task 1 and Marketo.
F1 task 2 retrieved a reference but the bounded index did not fit, so it keeps
the original request context. This check makes no model calls, generates no
answers and does not consult gold for routing.

These are **observed call paths only**. Unfinished/infra tasks and missing
receipts remain unknown; they cannot be called proven unaffected. If the
small matched test supports further use, Marketo's already-correct outcome
must be checked for regression as well as the two currently wrong outcomes.
This audit is a prioritization aid, not authority to select the best historical
answer or to claim a new full-cohort score without validation.

## Closed scan, negative index result and finite infra recovery

The closed scan used 614 real requests with 614 unique matched terminal
receipts, no orphan or duplicate IDs and 12 unknown-usage error receipts.
Those errors are included in accounting, not treated as free. The original
scan account window closed at $17.478648 observed movement. The 18 unscored
tasks consist of local/resource/connection interruptions and a later series
of explicit gateway HTTP503 CPU-overload failures. They are not all agent
errors. Valid modeled-SQL outcomes contributed 10 correct tasks, supplied
initial databases 6, and supplied-relation-only execution 1.

The field-index pair finished both actual task workers:

| Arm | Official correct | Requests | Elapsed |
| --- | ---: | ---: | ---: |
| Full supplied SQL, no index | 1 | 9 | 130.36 s |
| Same full SQL plus bounded index | 0 | 14 | 192.30 s |

All 23 requests have matched known-usage receipts and no model HTTP errors;
the frozen runtime remained unchanged. Actual upstream snapshots confirm the
index and the grid-based calculation were present in the two aggregate-module
requests. Both generated aggregate attempts nevertheless chose qualifying
data. Therefore this is not a failed context-injection bridge, and the test
does not support adding the index by default. It also demonstrates why a
single earlier F1 success is not an overall accuracy result.

The pair parent's final quota GET returned HTTP503 after both task workers
completed. Its raw parent state remains `stopped_with_error`; the separate
`closed_quality_audit.json` records valid quality results and the financial
closure limitation. The last successful balance observation shows $0.277494
movement for the pair, not a verified final itemized bill. No extra paired
generation or task retry was launched.

`recover_ordering_infra_once.py` now runs one separately declared pass over
exactly the 18 unscored infrastructure tasks. All original public input hashes
were rechecked before dispatch. Existing valid wrong answers, including the
20-step Zuora outcome, are excluded. Each selected task gets at most one new
attempt with the same frozen Extraction source, same context strategy,
8,192-token ceiling and 20-request cap. Neither the metric index nor the
offline CPU-retry primitive is enabled. The new pass has a separate $5
observed stop-dispatch and $50 reserve; it is not a reset of the original
scan's $20 allowance. Failed calls remain recorded, and no infinite recovery
loop or automatic expansion is permitted.

The follow-up quality readout is
`runs/spider33_20261027/ordering_fixed62_infra_once_r1/combined_report.json`.
It retains each prior unscored attempt and never replaces a valid outcome.
Wrong answers from this recovery are retained just like correct ones. Read
the scan, paired diagnostic and recovery quota windows separately rather than
charging the intervening paired diagnostic to the recovery stage.
