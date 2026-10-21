# Extraction Error Follow-Up

## Reviewed Population

Both complete 2026-10-17 runs were re-audited offline: 60 improved-control
tasks and 60 routed tasks. The unchanged comparator reproduces all 120
recorded labels. Clean reference SQL reproduces all 120 reference CSVs, and
retrospective physical reconstruction also matches all 120. Numeric-string
representation alone explains none of the failures.

Control remains 39/60 correct; routed remains 36/60. The union contains 26
distinct failing task variants; all 21 control and all 24 routed failures
have a manually reviewed primary cause. Each variant has exactly one primary
label, even when additional faults coexist.

| Primary outcome explanation | Control failures | Routed failures |
| --- | ---: | ---: |
| Source/entity-set selection | 8 | 10 |
| Physical column binding | 2 | 4 |
| Relationship/key semantics | 4 | 3 |
| Result grain / ordering / DISTINCT | 0 | 1 |
| Extremum scope or tie ambiguity | 3 | 2 |
| Question/reference conflict | 4 | 4 |
| Total | 21 | 24 |

Of the failures, 19/21 control and 22/24 routed results execute and return
nonempty rows. Each run has two no-result failures after the existing four
repair turns. The recorded request ledgers have no HTTP errors; these are
not widespread gateway timeouts.

The four question/reference-conflict records are four levels of one case
family, not four independent flaws. Other difficulty levels also share case
families. Official recorded accuracy is not adjusted or increased here.

## Specific Findings

### Evidence Ranking Can Mislead

The reconstructed public planning packet for the workshop case ranks
`data_5qfg.Result = dump_xcu8.Result` at heuristic score 0.90. These are
ordinary Accepted/Rejected labels, not submission identities. Joining the
two six-row tables by that label creates 20 rows; observed fanout is 3.333
on each side. The normalized submission-ID candidate scores only 0.75.

Code inspection explains the exposure: structural scoring is applied only
when both names look key-like, so ordinary category joins escape that
adjustment. The compact model packet also omits the already-computed fanout
numbers. These are correctable local evidence-policy weaknesses, not proof
that a model will use every corrected hint correctly. Valid many-to-many
relations must not be banned globally.

The entrepreneur case is harder: the incorrect Entrepreneur_ID join and
the actual People_ID join both score 0.775 with identical sampled uniqueness
and coverage. Both output six names, but one member differs. The planner
still reports low join-path risk. A high overlap score is not a calibrated
probability of semantic correctness; ties need explicit ambiguity rather
than an arbitrary first candidate presented as confident evidence.

In sports l3, the correct normalized Club_ID relation already appears in
the public packet (score 0.75, full player-side coverage), ahead of the wrong
Club_ID-to-Player_ID relation (0.67, player coverage 0.4). Both agents still
choose the latter. Evidence existence alone does not ensure SQL follows it.

### Bindings Must Cover Computation, Not Just Output

The rating task outputs only `title`. Both planners select item/review, but
the targeted column candidates contain only `item.title`; the rating column
is present in the full schema, yet has no targeted measure-role shortlist.
Control averages reviewer ID `col_37`; routed compares review ID `field_756`
to its average. Replacing the measurement with `review.k2` reproduces the
reference. Row-level rating and per-item average formulations happen to
produce the same answers on this data, so this probe cannot distinguish
their semantics generally.

The apartment task has two independent mistakes: it projects apartment IDs
as facility codes and filters room count instead of bedroom count. Fixing
only the output still gives seven wrong rows; fixing only the predicate
gives three rows with wrong values. Correcting both gives three matching
rows. This is why checking only output aliases or row count misses errors.

Some all-null opaque columns cannot be reliably distinguished from their
values. Museum l2 has three entirely null columns; control passes with
`field_110`, whereas retrospective metadata identifies opening hours as
`field_706`. Royal-family l2 similarly passes in control by projecting an
unrelated all-null description. More generated text cannot create missing
semantic metadata. These cases need source documentation, clarification or
an explicit uncertainty status, not fabricated values or automatic credit.

### Successful Joins And Repairs Still Need Identity Checks

Engineer l3 returns 20 rows in both variants, but control joins skill IDs to
engineer IDs, assigning the wrong skills to people. Changing only that FK
role produces the matching 20 rows. Equal counts are not validation.

Workshop control joins incompatible raw X-/EMP IDs and accepts ten unmatched
LEFT JOIN rows; routed instead produces 60 Cartesian combinations. Correct
normalization plus the inner relation gives six matching decisions. Keeping
LEFT JOIN after normalization gives eleven rows, so normalization and result
scope are separate issues.

Several l3 failures use clean-looking decoy copies and offset matching.
The existing offset helper shifts each numeric minimum to one and checks
overlap. This can make unrelated ID ranges look compatible; it cannot
establish entity identity or source authority. The failed rating l3 query
joins shifted copies successfully and still outputs two wrong titles.
Reference-registry membership is used here only for diagnosis, not as a
runtime rule. A non-reference copy is not automatically a wrong answer:
three passing control l3 queries also use such copies. Trusted production
source/catalog metadata is preferable to guessing authority from filenames.

### DISTINCT And Extremum Scope Need More Precise Semantics

Routed store l2 adds DISTINCT names while ordering by a non-projected invoice
date. This does not explicitly select each customer's latest transaction;
deduplication changes which date represents a name. Removing DISTINCT alone
matches on this case. An explicit customer grouping ordered by MAX(date)
also matches here. Neither observation licenses universally stripping
DISTINCT or treating transaction and customer grain as interchangeable.

The cheapest-product question produces six associated complaints involving
five staff members. Limiting the product subquery to one row does not limit
the final one-to-many result. The reference limits the final result to one
without a unique tie policy. This is partly an underspecified grain/tie
decision, not simply an inference failure.

Mountain/photos asks for photo IDs/names but its reference returns mountain
IDs/names and adds an unstated Height > 4000. All four levels retain this
task-definition conflict. Routed l2 and both l3 variants also introduce
additional source/column errors; the flawed reference does not excuse them.

## Recommended Order

| Priority | General change to test | Expected extra work | Limit |
| --- | --- | --- | --- |
| 1 | Improve JOIN evidence: expose ambiguity, penalize unsupported label-driven fanout, retain compact fanout stats, and compare executed join keys with available evidence. | Reuse current profiles; local checks before any targeted repair. | Do not force the top-scored key or ban valid many-to-many joins. |
| 2 | Add compact bindings for filter and aggregate roles as well as outputs; distinguish ID/measure evidence and check claimed bindings against SQL. | Small structured evidence replacing redundant text, not a full new prompt. | Opaque names and numeric values may remain ambiguous; kN is not proof of an ID. |
| 3 | Check result grain: DISTINCT plus non-projected ORDER BY, unrequested Cartesian joins, final cutoff after fanout. | Mostly AST checks; at most a targeted local comparison when warranted. | Requires question semantics; warnings should not become universal SQL bans. |
| 4 | Make offset-only repairs provisional and incorporate authoritative source/schema metadata when available. | Existing local samples and selective bounded review. | Offset overlap alone cannot identify a source, even with a held-out sample. |

Do not globally enlarge prompts, raise token/turn caps or turn on the broad
self-confidence risk gate. Those actions do not target the measured faults.
The first two changes are the most promising low-cost next experiment, but
no accuracy gain is claimed until a new model run verifies it. Changes should
also be tested on previously unused cases, not repeatedly tuned to these 60.

## Evidence And Limits

No new model calls were made, and no runtime SDK code changed in this
follow-up. Only diagnosis tooling, annotations and reports were added.

Local reference-guided probes localized matching alternatives for seven
control failures and eleven routed failures (eight and thirteen matching
probe executions respectively). They are not new model successes, not an
automatic gain forecast, and do not alter the original scores. Multiple
probes can refer to the same task. Some matching probes also involve
semantically ambiguous or null-heavy references.

Artifacts in `runs/extraction_error_review_20261018/`:

- `control_audit.json`, `routed_audit.json`: reproduced scores, profiles,
  clean/oracle checks and retrospective source diagnostics.
- `reviews.json`: primary review annotations and exact diagnostic queries.
- `control_reviewed.json`, `routed_reviewed.json`: probe results and public
  planning reconstruction. Reconstructed planning is not a captured HTTP
  request and is labeled accordingly.
- `summary.json`: reconciled categories and unique localized task lists.

Reproduce with `audit_extraction_cases.py` and `review_extraction_pair.py`
under `packages/tableflow-bench/extraction/scripts/`. Both forbid network
requests during offline analysis. Original run records remain untouched.
