# Current Spider Failure Profile And A Low-Cost Mechanism

## Scope And Preserved Quality

This is posthoc analysis of the closed ordering-context fixed62 result,
not a new model evaluation. The canonical score remains20/62 (32.3%):
53 valid outcomes,50 delivered candidates and9 infrastructure-unscored tasks.
All20 correct labels are retained from captured official results rather than
regraded. The30 incorrect delivered candidates were inspected with the same
official comparison semantics, without regenerating SQL or changing scores.
No model calls or API costs were incurred by the analysis.

| Observation | Tasks |
| --- | ---: |
| Retained officially correct | 20 |
| Submitted incorrect: output population/row-count mismatch | 20 |
| Submitted incorrect: value or mixed mismatch without a universal row-count explanation | 8 |
| Submitted incorrect: required target relation unavailable | 2 |
| Valid agent failure without submission | 3 |
| Original infrastructure-unscored, not called wrong | 9 |

The30 delivered wrong cases are thus not mainly failures to submit before a
wall-clock cutoff. Their mismatch categories describe observations, not proof
that every case has the same causal bug. Multiple relations in a task can fail
for different reasons. All3 valid non-submissions used20 shared requests:
Airbnb had6 module invocations, TPC-H002 had1, and Zuora had2. Some failed module
calls also hit their own turn cap; a full20 shared-request cap does not imply
every nested module gets20 turns.

Evidence:
`runs/spider33_20261028/ordering_closed_error_profile_r2/report.json`.
It is a metadata-only correction of r1: the9 already-known infrastructure
outcomes do not have a valid-scoring summary hash, and must be classified
before requiring that hash. The53 valid profiles are reused unchanged. No
additional database query or scoring attempt was made for the correction;
the original r1 code and report remain preserved.

## Evidence Examples

- `analytics_engineering001`: final purchase-order and reporting tables each
  have15 rows rather than103. This alone does not establish which join or
  public specification interpretation is responsible.
- `movie_recomm001`: delivered watched-movie output has4 rows rather than56,596.
  The captured source bridge records100,836 ratings and9,742 MovieLens titles,
  with zero recorded bridge roundtrip mismatches. This is not evidence that
  the source bridge passed only a four-row preview to the query executor.
- `f1001`: row counts agree on the failing scored relations, but pole-position
  counts and related name/rank vectors do not all match.
- `lever001` and `sap001`: required scored relations cannot be queried from
  the delivered database. This is an artifact/completeness observation, not
  evidence of a transport outage.

## Regex Expression Counterexample

The final captured `movie_recomm001` module SQL cleans title suffixes before
an equality join. A literal-pattern probe used the unchanged original public
database, exact saved SQL literal decoded by DuckDB, and the captured module
request verified by SHA256. No reference SQL or expected answer values were
used to decide the diagnostic pattern change.

| Public-input check | Original pattern | One-level escape reduction |
| --- | ---: | ---: |
| Title rows checked | 9,742 | 9,742 |
| Pattern matches | 0 | 9,718 |
| Title values changed | 0 | 9,718 |

The saved pattern is overescaped for its intended parenthesized-year removal.
It executes without a SQL exception but leaves every observed title unchanged.
This supports a concrete candidate improvement: bounded checks of whether a
requested regex transformation matches or changes public input samples.
Such evidence could be supplied to an already-budgeted repair action, rather
than increasing all prompts, generating a portfolio or extending timeouts.

This probe does NOT prove the complete query becomes officially correct,
replace the4-row submission, or authorize automatically removing backslashes.
Literal-backslash matching is legitimate SQL. A generic implementation should
report observed activity and uncertainty, not rewrite every escaped pattern.
It must also abstain when the input binding, regex dialect or transformation
purpose is unknown. Paid efficacy validation and production promotion have
not been performed for this idea.

Evidence: `runs/spider33_20261028/movie_regex_public_probe_r1/report.json`.
Recorded source database SHA256:
`1313fd0e84f10804d1117498b5cbd3f02346a77e5b9c673d102b468458126c0a`.
The source database, saved SQL and submitted candidate are unchanged.

## Analysis Limits

The offline profiler uses one worker, one DuckDB thread per connection,
a512MB engine-memory setting, a90-second process guard and a100,000-row cap
for value comparisons. Different row counts are checked without fetching large
frames. Equal counts above the cap stay unverified, not incorrectly marked as
value mismatches. For Tickit002, a177,417-row relation was not value-compared;
another required relation independently had a row-count mismatch, supporting
the task-level population-mismatch classification. No hidden output values
are exported into generation inputs.

Seven analysis tests passed, covering recursive candidate views, bounded row
comparisons, path boundaries, preserved uncertainty, canonical invalid records,
and DuckDB rather than Python regex escaping semantics. These tests establish
analysis behavior, not new model accuracy.
