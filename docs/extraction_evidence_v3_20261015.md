# Bounded Extraction Evidence Improvements

## Changes And Cost Controls

This revision targets the observed dependency/source, key-selection and null
provenance errors in the 60-task HDRBench development audit. It changes the
public hybrid Extraction path, not a benchmark-specific execution harness.
No benchmark identifiers, reference mappings, gold SQL or scorer feedback
are used by the product.

| Change | Behavior | Additional work |
| --- | --- | --- |
| Dependency-aware source planning | Covers explicitly named question tables/columns in addition to output aliases; missing dependencies remain visible. | Local lexical matching on already loaded schemas. |
| Structural JOIN evidence | Ranks candidate keys using directional row coverage, observed uniqueness and fanout alongside existing evidence. Partial samples carry less weight. | Bounded samples, profiled once per column per ranking pass. |
| Cautious ID normalization | Prefix/zero alignment is only a candidate; conflicting prefixes and normalization collisions prevent treating it as usable alignment evidence. Unparseable IDs remain in coverage denominators. | Reuses the same samples. No automatic SQL rewrite. |
| Null-origin observation | Distinguishes source nulls from unmatched LEFT JOINs for directly projected all-null outputs. | At most one cached local diagnostic query per eligible SQL. No additional model call. |
| Compact evidence | Replaces verbose JOIN strings with compact coverage fields; avoids ranking the same sources twice while preparing one context. | No larger global context or retry budget. |

The null check is observational, not a failure gate. Valid optional joins,
genuine nulls, and one-to-many relations remain allowed. It neither changes
query output nor automatically initiates model repair. Its evidence appears
in `sql_history[].result_quality`. Remote databases are not probed. Complex
SQL scopes are left unverified rather than guessed.

Dependency coverage is limited to conservative lexical schema mentions. It
cannot prove that every implicit filter, aggregate or membership dependency
has been understood. The existing source-pool limits also remain. Sampled
uniqueness/coverage does not establish database constraints or semantic key
identity. Ambiguous dirty columns and decoy sources are not fully solved.

## Offline Verification

Artifact: `runs/extraction_evidence_v3_20261015/offline_replay.json`.
Replay explicitly forbids HTTP requests and uses no model calls.

- Prepared current public planning evidence for all 60 tasks.
- Re-executed the 58 historically executable saved queries: all 58 still
  execute, with identical rows and unchanged answer-match outcomes.
- The review/item dependency example now includes both sources instead of
  selecting the item table merely because it supplies the output title.
- The club/player example ranks the actual foreign key above the accidental
  primary-key overlap: player-row coverage is 100% versus 40%.
- Detected the known all-null attraction-hours result as an unmatched JOIN;
  four other observed null projections remain classified as source nulls.
- Average initial message size is 6,153.95 characters versus the saved v2
  5,815.15 (+5.8%). Character counts are not billed token counts.
- Mean local planning time is 0.096 seconds in this replay, excluding initial
  schema construction. This is not an estimate of HTTP generation latency.

These are evidence and non-regression checks, not new model answers. The
previous complete v1 answer-match result remains **38/60**.

## Four-Task Live Check

Run: `runs/extraction_evidence_v3_20261015/smoke`.
Explicit subset: `runs/extraction_evidence_v3_20261015/smoke_tasks.json`.
Two workers, public `ExtractionEntry.extract`, model `claude-sonnet-5`.
Model/turn/output budgets are unchanged. No failed task was retried.

| Development task | Previous v1 match | Current match | Current elapsed |
| --- | --- | --- | --- |
| sports_competition 03356 / l2 | No | Yes | 25.86 s |
| epinions_1 01700 / l2 | No | Yes | 52.42 s |
| assets_maintenance 03133 / l0 | Yes | Yes | 14.66 s |
| flight_company 06376 / l1 | Yes | Yes | 15.09 s |

All four completed on the fast path: four model requests, zero request
errors, zero missing-usage records and zero unfinished requests. Provider
usage totals: 8,404 input tokens, 4,616 output tokens, no reported cached
input. Monetary cost remains unknown because no verified gateway price is
configured; it is not reported as zero.

Mean task elapsed time is 27.01 seconds. Three responses reached the
existing 1,200-output-token limit; usable SQL was still parsed and matched,
but truncation remains a risk for other tasks. The limit was not raised.
Per-request write-ahead and completion ledgers are retained, including error
attempts if any. The runner stops scheduling after infrastructure failures
and supports explicit small subsets without silently broadening a test.

This deliberately selected sample includes two known failures and two
controls. Its 4/4 outcome supports proceeding, not a claim of 100% general
accuracy or causal proof of any individual change. No new full 60-task run
was launched to avoid spending tokens before review.

## Regression Tests

- `scripts/check_extraction_dev.ps1`: **88 passed**.
- Complete extraction test directory: **270 passed, 9 failed**.
- All nine failures are the previously known BIRD InteractiveSQLAgent
  protocol expectations (SSE/non-JSON recovery, JSON framing, route/overload
  retry behavior, and repeated runtime context), not new failures.
- Full test receipt: `runs/extraction_evidence_v3_20261015/regression.xml`.
- Pre-change source backup: `runs/extraction_evidence_v3_20261015/before_source.zip`.
- Tested product source: `runs/extraction_evidence_v3_20261015/measured_source.zip`.

The historical audit and experimental records were not replaced. No new
large benchmark datasets were downloaded, and no code was committed or
pushed as part of this change.
