# Extraction Accuracy Iteration Toward 52/60

Final audited result and reproducible configuration are in
`docs/extraction_goal52_results_20261020.md`. The fresh `relational_grain60`
completed all 60 tasks with 52 correct, 60 executable SQLs, zero API failures,
complete request accounting and all 39 runtime/workspace source hashes matching.
Offline scoring and SQL reexecution reproduce every result. The preceding
`text_property60` stopped at 44/53 completed and remains an incomplete trial;
it was not merged into the new result. Extra LLM planning/review remains off.

## Acceptance

The fixed cohort remains the same 60 HDRBench development variants (15 question
families, four variants each). Completion requires at least 52 correct in one
complete run, external scoring replay, fixed source hashes, no unresolved
infrastructure failures, and accounting for every attempt. Pilot results and
per-task best-of unions cannot meet this gate. Reference SQL, hidden mappings,
and answers are excluded from runtime inputs.

The earlier complete baseline is `format_adaptive60`: 46/60, with all 60 SQL
executions successful. The new complete audited run reaches 52/60. Four variants
have a documented question/reference conflict; their scores and denominator are
unchanged. See the final report for all-null field ambiguity, failed experiments,
sequential-comparison limitations and the fact that this is a development cohort.

## Negative Experiments

All directories below are under `runs/extraction_goal52_20261019`. These are
different cohorts, not results that may be merged into a single accuracy number.

| Run | Correct / planned | Mean task seconds | Requests | Input / output tokens |
| --- | ---: | ---: | ---: | ---: |
| baseline46_control24 | 16/24 | 6.25 | 25 | 222818 / 4827 |
| bridge_retention24 | 15/24 | 7.12 | 26 | 235809 / 5642 |
| evidence_checks24 | 15/24 | 10.83 | 32 | 209646 / 10715 |
| column_alignment24 | 15/24 | 8.31 | 27 | 258691 / 6148 |
| population_review24 | 14/24 | 8.10 | 28 | 221749 / 6551 |
| aligned_review12 | 7/12 | 7.41 | 12 | 107645 / 2603 |
| role_review3 | 2/3 | 29.34 | 8 | 21934 / 7363 |
| relation_review4 | 0/4 | 22.15 | 8 | 22882 / 7207 |
| safe_repair4 | 0/4 | 107.78 | 8 | 48842 / 8732 |
| validated_control8 | 2/8 | 42.67 | 10 | 40627 / 12212 |
| validated_alignment8 | 4/8 | 38.91 | 13 | 64527 / 13665 |
| grounded_budget4 | 3/4 | 48.07 | 5 | 24095 / 10383 |
| output_role3 | 1/3 | 37.82 | 4 | 15619 / 7334 |

Prompt expansion and narrow review did not yield a net gain over the 24-task
contemporaneous frozen control. Disabling unsafe arithmetic repair alone also did
not fix source selection; one repair took 326.74 seconds. These are retained as
negative evidence, not advertised as accuracy improvements.

The eight-task validated alignment run gained two answers over its fixed-source
control, with no paired losses. Its 38.91-second mean covers final task attempts;
including two superseded ReadTimeout attempts raises the all-attempt mean to
61.58 seconds. Unknown usage on these timeouts is not zero cost. The control and
treatment were not randomized repetitions; parts overlapped in wall time.

The four-task grounded/budget probe changed both context policy and generation
budget, so its 3/4 result does not isolate an output-budget effect. Its parts and
review-item queries succeeded, but anonymous apartment fields remained wrong.
The subsequent structural-diversity probe completed 4/4 records with two correct,
one SQL-answer error, and one unresolved transport failure after an SSL failure
and one ReadTimeout retry. It is not a complete valid four-task accuracy result.

## Confirmed Product Defects and Changes

1. The previous repair helper fitted independent ID ranges by subtracting their
   minima. It then declared the synthetic overlap high confidence and automatically
   submitted the SQL. In the parts case this produced `ZZ_middle`, from a wrong
   copy. This was a local repair defect, not merely an LLM hallucination.
2. The offset-fitting path has been replaced by collision-checked format-only
   normalization, with a complete unique parent and sampled child coverage gate.
   Prefix, padding, and integer representation changes remain supported. This
   establishes a candidate format relationship, not semantic identity.
3. A different numeric-overlap key cannot now be automatically submitted merely
   because its SQL returns rows. Compound ON predicates and aliases are preserved
   when normalizing an existing key. Unsupported compound-key replacement is left
   to explicit review rather than silently discarding predicates.
4. Numeric key inspection uses Decimal rather than binary floating point. Large
   adjacent integer identifiers no longer collapse into a false match.
5. Opt-in column-name hypotheses can now use shared numeric record anchors only
   when at least three distinct independent non-anchor attribute patterns also
   corroborate the record pairing. Text anchors retain their earlier bounded
   behavior. All-null, constant, ambiguous, and unsupported mappings are excluded.
   A detected value difference transfers a name hypothesis only: it does not
   authorize rewriting physical data or create a new join offset.
6. Opt-in relationship-role checks now respect separate SQL scopes and cover
   simple IN subqueries and base-table joins alongside unrelated CTEs. They do not
   assume CTE output lineage or mix reused aliases across subqueries.
7. Repair with column alignment enabled receives the same bounded local source
   evidence as generation, including alternatives to the initial table pair. No
   extra LLM call is used to compute this evidence.

8. Relationship packets preserve different observed cardinality structures before
   keeping a second similar edge for a table pair. Previously several overlaps
   with small numeric measures could crowd out an actual identifier candidate.
   The same eight-edge and two-edge-per-pair budgets remain in force.
9. A named related-entity ID is now sufficient to flag a competing own-record ID
   for review; it need not first receive an anonymous-column alignment label.
   This remains advisory rather than a mandatory FK substitution.
10. Generation output budget is explicitly configurable, recorded in run metadata,
    and immutable on resume. The default remains 1200. The latest trial uses 2400
    because multiple previous replies ended with `finish_reason=length`; complete
    JSON alone did not prove their reasoning was unaffected. This is a measured
    experiment, not evidence that all tasks need a larger budget.

The output-role review probe corrected one projected field but also invented a
different JOIN and added DISTINCT. It did not achieve a net gain and is excluded
from the latest trial (`fast_evidence_checks=False`). Its diagnostic is available
only under the separate explicit evidence-check opt-in; no hard numeric-code ban
or fabricated NULL answer was introduced.

The new behavior is checked with synthetic regressions independent of benchmark
names and answers. The focused offline suite passes 213 tests. The full archived
suite passes 395 tests and retains the same nine BIRD interactive-protocol
failures documented before this iteration. These are implementation checks, not
proof of higher model accuracy.

## Next Measured Gate

`grounded_validated60` was rejected by the target futility gate after 38/60 tasks:
29 correct, 38 executable, no API errors, and no unfinished API attempts. Even
perfect results on the remaining tasks could reach only 51/60. It is an incomplete
rejected candidate, not a 60-task accuracy score. All 41 model requests are retained
(157964 input, 69456 output tokens). It is not a net quality improvement over the
46/60 reference; local gains came with regressions on previously correct variants.

This attempt used isolated
frozen source at `grounded_validated_src/tableflow/extraction`, the same 60 tasks,
requested `claude-sonnet-5`, two workers, grounded context, column alignment and
relationship review, and a 2400-token generation cap. Evidence checks and broad
semantic review are off. All 35 Python source hashes matched its run manifest
after launch. Its unified-extractor source directory must remain immutable.

Exec session 30061 was polled to terminal with exit code zero; the stop was the
experiment's deliberate futility guard, not a successful quality gate.

`format_validated60` is the next whole-cohort experiment. The only treatment
change is `grounded` to `format_adaptive` context routing. It uses the exact same
35-file frozen source and all other recorded policy settings, including 2400
output tokens. This tests whether blanket heavy evidence caused avoidable
regressions. The earlier trial's successful task records are not carried into
this experiment. No per-task best-of union is permitted.
This experiment subsequently stopped at 34/60, 25 correct, all 34 executable,
with no API errors or unfinished requests. The target ceiling was again 51/60.
Its process handle 56842 was no longer present when checked at 22:07, and both
the final summary and futility marker confirm termination. It must not be resumed
as though it were a valid full-cohort success.

Request infrastructure errors stop new scheduling after one
error, while already active tasks may finish. A development futility gate also
stops when fewer than 52 correct could remain possible; that would be an
incomplete rejected candidate, not a completed 60-task score. No agent-answer
failure may be retried in place. Only verified transport failures may receive a
bounded retry, preserving prior records and usage.

Gateway prices are not verified, so dollar cost remains unknown rather than zero.
All request usage, including failed experiments, is retained. Cached-input tokens
are a subset of input tokens and must not be added to input totals a second time.

## Record-Correspondence Iteration, 22:07 Onward

The next changes do not increase model call counts for local repairs:

- Uniform textual prefixes/suffixes can supply a column-name hypothesis across
  unique matching values. They cannot strip a returned value, select an
  authoritative source, or authorize an arithmetic ID transformation. Numeric
  prefixes alone cannot become textual record anchors.
- Role diagnostics expose corroborated alternative physical keys in other copies,
  including the distinction between a record counter and a ranking column.
- The optional `fast_role_bridge` path can correct a wrong key through an observed
  record copy. It requires complete samples of at most 128 records, unique shared
  anchors, at least two independent corroborating attributes including one exact
  attribute, a compatible related-entity role, and complete child coverage into
  a unique target key. All other SQL predicates, projections, limits and ordering
  are retained. Outer joins, arbitrary arithmetic, ambiguous candidates, incomplete
  samples, and explicit semantic documentation are not rewritten automatically.
- Direct role corrections require an actual runtime column-alignment hypothesis;
  IDs that merely have the same numeric domain are not sufficient.
- For a clearly requested subset omitted from a single-table query, a fully
  supported membership relation may be added with SEMI JOIN. This preserves target
  row multiplicity instead of adding DISTINCT. Ambiguous membership paths remain
  unrepaired. There is no answer lookup or reference-aware SQL generation.
- A failed local execution rolls back to the original successful result. Accepted
  local changes are retained in `semantic_review_history` with
  `outcome=local_record_role_repair` and `model_calls=0`.
- Output binding alternatives are surfaced compactly when a required alias has a
  record-aligned candidate. Physical-name candidates remain visible; sampled
  role-compatible key paths are observations rather than source-authority scores.
- The opt-in semantic planner now receives grounded relationship observations;
  previously it read only the legacy `join_candidates` key. Its budget also honors
  a larger explicitly selected generation budget. Planning remains disabled in
  the new local-repair experiments below.

Synthetic regressions cover preserved compound predicates/aliases, reversed JOIN
order, repeated anchors, missing corroboration, incomplete samples, documentation,
outer joins, ambiguous role candidates, failed local execution, and subset versus
all-entity requests. The focused suite passes 233 tests as of this snapshot.

Offline replay of the two original failed entrepreneur/item-review SQL queries
produced correct externally scored results through local record bridges, with
zero model requests. This is a diagnostic replay, not a new 60-task score.

| Run | Outcome | Model requests | Interpretation |
| --- | --- | ---: | --- |
| affix_role8 | 4/8 correct | 12 | Label/diagnostic changes alone did not yield a net accuracy gain; mean 55.50 seconds. |
| record_bridge4 | 3/4 correct | 5 including one timeout | The entrepreneur answer was locally corrected with one generation request, 27.95 seconds total. One parts answer remained wrong. |
| focused_bridge8 | In progress | See ledger | Candidate-context generation, column alignment, local role bridge; no LLM population review or semantic planning. |

`record_bridge4` used a frozen source before the later SEMI JOIN and output-index
changes. Its 30.98-second final-attempt mean excludes the superseded 90.73-second
ReadTimeout attempt; all-attempt time and unknown timeout usage remain in accounting.

That experiment used `focused_bridge_src/tableflow/extraction` as immutable
source, with the unchanged eight-task manifest `validated_probe8.json`, requested
`claude-sonnet-5`, two workers, and 2400 generation tokens. Live handle at launch:
session 64880, 22:35 local time. Poll it before deciding whether it stopped.

## Precision Review Gate And Lean Whole-Cohort Validation, October 20

Subsequent verified terminal results:

- `focused_bridge8`: 5/8 correct, ten requests, mean 41.33 seconds. A later
  implementation applies the same local role guard after SDK repair, addressing
  the integration gap where repair could reintroduce a wrong record key.
- `record_guarded60`: 30/60 completed, 22 correct, seven executable wrong answers
  and one API ReadTimeout. Scheduling stopped at the configured transport-error
  threshold, not the accuracy futility gate. Offline scoring reproduced all 30
  stored decisions. The 30-task intersection with the complete reference is also
  22 correct; three local gains coexist with two answer regressions and a timeout.
- `field_plan5`: 3/5 correct, nine requests, mean 54.66 seconds. Planning did not
  resolve all anonymous-field semantics and is not adopted as an always-on stage.

An experimental, opt-in `fast_precision_review` checks specific binding,
membership and result-grain discrepancies after both fast and repaired results.
It makes at most one additional request, preserves unrelated SQL clauses, rejects
fabricated NULL, rolls back invalid or unresolved proposals, and accounts for
rejected/failed requests. Clear cases make no additional model call. It is off by
default. A later workspace hardening additionally rejects a large LIMIT as a
substitute for a single-entity contract; the pilot's frozen source predates that
extra check and is retained unchanged.

The paired six-task development pilot used identical frozen source, manifest,
model, format-adaptive context, column alignment, local role bridge, 1200 generation
tokens, and one worker per arm. Only precision review differed:

| Arm | Correct | Requests | Mean seconds | Input / output tokens |
| --- | ---: | ---: | ---: | ---: |
| precision_control6 | 5/6 | 10 | 44.11 | 100028 / 10736 |
| precision_treatment6 | 4/6 | 12 | 51.28 | 102996 / 15527 |

No review proposal was accepted: both reviews kept their initial answer, including
the incorrect entrepreneur-field binding. The arms generated different initial
SQL, so the one-task score difference is NOT proof that reviewing caused the
regression. The important verified observation is two extra paid requests and
no rescued answer. There were no transport failures. Do not merge arm successes.
`precision6_comparison.json` retains exact task-level comparisons and usage.

`lean_record60` now tests the control policy across the unchanged complete 60-task
cohort using immutable `precision_guard_src/tableflow/extraction` (37 Python
files), requested/reported `claude-sonnet-5`, two workers, format-adaptive context,
column alignment and local role bridge. Planning, semantic/evidence/population
review and precision review are off. Generation remains 1200 tokens, the request
timeout is 90 seconds, transport-error stop is one and target futility stop is 52.
Live handle at launch: 78792, October 20 10:01 local. Check the live handle and
records before claiming completion. No score above the complete 46/60 reference
is established by launching this run. Every request remains in the durable ledger.

The design direction is consistent with separating schema linking from SQL
generation and testing relationships, as studied in
[DIN-SQL](https://arxiv.org/abs/2304.11015) and
[CHESS](https://arxiv.org/abs/2405.16755). This implementation is not a reproduction
of either framework, and their reported accuracy gains are not evidence of gains
here. Only the fixed-cohort local experiments and eventual full 60-task run count.
