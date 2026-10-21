# Extraction error-case analysis

## Scope And Method

This audits the latest complete development comparison:
`runs/extraction_generalized_v1_claude_20261015`, Claude Sonnet 5, 15 original
HDRBench variant-A cases at four levels, 60 task records. It does not describe
the unfinished v2 check, official BIRD/Spider scores, or all three models.

Original answer match remains **38/60**. All 22 failures were reviewed. Twenty
returned executable, nonempty results; two returned no usable result. Upstream
HTTP/transport errors in this complete run were zero. The main accuracy gap
therefore cannot be explained as widespread request timeouts.

No additional model calls were made. The audit:

- Recomputed all 60 stored scores from saved rows; all matched the saved labels.
- Replayed the reference SQL on clean data; all 60 reproduced the reference CSV.
- Reconstructed the intended physical inputs using retrospective registry,
  column mappings and inverse transforms; reference SQL then matched 60/60.
  This is an oracle diagnostic, not a model run or a fair product input.
- Replayed saved queries and inspected physical column values, nulls, relation
  keys, source identities, repair metadata and reconstructed v1 planning hints.
- Executed seven reference-guided SQL counterfactuals for column/relation
  mistakes; all seven matched. They are evidence of localization, not seven
  newly solved model tasks, and do not change the original score.
- Checked whether mismatches were merely numeric string representations such
  as 1 versus 1.0; none of the 22 failures was explained solely that way.

## Primary Failure Categories

Each failed task has one primary review label below, chosen to explain the
observed outcome. Multiple faults can coexist. Repeated difficulty levels
are correlated variants, not independent questions.

| Primary category | Task records | Concrete observations |
| --- | ---: | --- |
| Wrong source selection / decoy contamination | 6 | Clean-looking replica tables are selected over intended inputs; making their IDs joinable does not validate their source identity |
| Wrong physical column or fabricated replacement | 4 | Random extra column used as facility code; room count used as bedroom count; attraction type as opening hours; reviewer ID as rating; missing details filled with unrelated names |
| Wrong relationship or missing membership restriction | 3 | All people returned as entrepreneurs; club ID joined to player ID rather than club foreign key |
| Extremum cardinality / underspecified ties | 4 | Three price-minimum variants plus one youngest-gymnast variant return all qualifying ties while the reference selects one without a tiebreaker |
| Question/reference semantic conflict | 4 | One photo question repeated at four levels; reference asks for mountain fields and an unstated height threshold |
| Repair exhausted without submission | 1 | Existing four-turn repair budget exhausted after invalid proposals; no usable result submitted |
| Total | 22 | Original outcomes retained |

The first three categories account for 13 primary labels. They are the clearest
targets for general extraction improvements. The four tie cases and four
question/reference conflicts require evaluation-contract review as well as
model analysis, not silent score inflation or gold-specific prompt patches.

## Representative Evidence

### Wrong Columns And Relationships

- `apartment_rentals/01238/l2`: `extra_452` contains random numbers but was
  exposed as `facility_code`; `field_441` is room count, not bedroom count.
  Correcting those two bindings locally changes seven incorrect rows into the
  expected three. This is semantic binding failure, not SQL syntax failure.
- `epinions_1/01700/l2`: the query compares reviewer ID `col_37` with its own
  average instead of rating `k2`. Correcting that binding changes four titles
  into the expected two.
- `sports_competition/03356/l2`: `club.k0 = player.Player_ID` is executable
  but relates unrelated entity identifiers. The actual foreign key is
  `player.k1`; the wrong join returns six rows, the correct one fifteen.
- `cre_Theme_park/05921/l2`: the actual detail field is null. `COALESCE` over
  unrelated attraction description/name fills it with cafe/parking instead.
  Missing information should not be silently replaced by another attribute.

All-null opaque columns also reveal a limit of inference from samples alone.
For `cre_Theme_park/05916/l2`, several anonymous columns are entirely null;
unique semantic identification is underdetermined without additional metadata.
This is a reason to represent uncertainty or request documentation, not to
hardcode the hidden benchmark mapping.

### The Local Planner Can Supply Misleading Advice

This is not exclusively an LLM capability problem. Reconstructing v1 hints
from its retained source snapshot exposed two general planner weaknesses:

1. Output coverage is mistaken for complete query coverage. In the review-rating
   question, the recommended set contains only `item` because it covers the
   output `title`. It omits the `review` dependency required for filtering and
   computing the average. Other plans still recommend a minimal set while
   explicitly listing an unresolved output requirement. The old instruction
   calls such a plan the strongest coherent plan even when it is incomplete.
2. Raw key overlap can favor the wrong JOIN. For the club/player case, the wrong
   `Club_ID -> Player_ID` candidate has six overlapping distinct values and is
   ranked before the correct `Club_ID -> Club_ID` candidate with five. Both
   have confidence 0.55. Distinct overlap does not measure expected entity
   coverage or establish the intended relation; the wrong join loses nine
   player rows.

Hints are advisory, and no randomized ablation was performed, so this does
not prove they directly caused every wrong answer. It does establish that
the local evidence is incomplete or misleading in these examples. The recent
v2 compaction removed the strongest-plan instruction but has not repaired
the underlying coverage and join-ranking algorithms.

### Source Selection Is Not Solved By More SQL Repair

In six primary source-selection failures the model selects one or more
non-reference sources, including convenient clean-name replicas. Examples:

- Apartment l3 repairs shifted IDs between two decoys and obtains seven
  facility rows instead of three.
- Review l3 repairs shifted IDs between two decoys and returns pear/blue hoodie
  rather than orange/cup.
- Royal-family l3 searches a decoy attraction table for royal/palace/castle
  keywords instead of using family membership through the actual relation.
- Complaint l3 additionally joins a staff ID to a gender column, yielding
  no usable result. Source and column mistakes coexist.

The intended-source labels used here come from diagnostic-only metadata.
The runtime does not receive that metadata. A source lacking clear provenance
cannot be made authoritative merely by preferring its readable column names.
Some cases may need user-provided source documentation rather than a more
confident automatic guess.

### Ties And Reference Ambiguity

The complaint question has six qualifying complaint rows involving five staff
members at the minimum product price. The model returns those qualifying rows;
the reference uses `ORDER BY price LIMIT 1` without a secondary order. It is
reasonable to flag a mismatch with the singular requested answer, but the
reference does not specify which tied complaint should win.

For the youngest gymnast, a diagnostic query on the correct intended inputs
finds **two 20-year-olds**, with points **57.649 and 57.398**: exactly the saved
answer's value set. The reference takes one with `LIMIT 1`. This is why its
primary label is ties rather than source selection. The saved SQL still has
an independently unsafe decoy-source and performance-score JOIN; it is not
therefore endorsed as a correct retrieval process.

The photo question literally asks for photo id/name. Its reference selects
mountain id/name and filters height above 4,000, which is absent from the
question. This affects four records of the same question. The l3 trace also
selects a decoy, so this is not a claim that all four traces are otherwise
flawless. Do not teach the product to invent the hidden threshold.

Original scores are frozen. Any future corrected question, tie policy or
alternate answer set must be versioned and evaluated separately, not silently
used to upgrade the historical 38/60 result.

### Passing Answers Can Still Have Wrong Retrieval

Three of the five answer-matching l3 tasks use a non-reference source. Source
identity alone is not a proof of different answer values, but matching output
also does not prove the intended retrieval was performed.

The museum l3 query is a concrete example: it joins on a random extra column
and then a transportation-mode field. A coverage probe finds **three output
rows and zero matched actual attractions**. Its LEFT JOIN still produces the
expected null opening hours, so the answer comparator reports a match. This
is a process-validity weakness masked by null outputs, not a reason to quietly
deduct from the frozen answer-match metric.

## Recommended Order Of Work

1. Correct the development evaluation contract separately: document the photo
   question conflict, specify how ties are scored, and keep raw and revised
   evaluation versions distinct. Never expose reference mappings to runtime.
2. Improve planner completeness and confidence. Cover predicates, membership,
   aggregates and sorting dependencies as well as SELECT outputs. An incomplete
   candidate plan must be marked incomplete, not advertised as authoritative.
3. Improve relation evidence with entity identity, directional row coverage,
   uniqueness and fan-out. Validate ID normalization with evidence; blindly
   stripping prefixes can also collapse distinct identifiers. Do not impose
   100% join coverage universally when legitimate filters may remove rows.
4. Add inexpensive targeted result checks for suspicious bindings, missing-data
   substitution, empty JOINs and unexpected entity loss, then repair only when
   evidence warrants it. More global prompt text or blanket retries will not
   fix a misleading source/relationship hypothesis.

These are next-step recommendations, not implemented or newly measured quality
improvements in this audit. No product behavior, historical scores, request
limits or model prompts were changed during this analysis.

## Reproduction

```powershell
.\.venv\Scripts\python.exe packages/tableflow-bench/extraction/scripts/audit_extraction_cases.py `
  --run runs/extraction_generalized_v1_claude_20261015 `
  --bench-root packages/tableflow-bench/extraction/data/hdrbench_baseline15 `
  --annotations runs/extraction_case_review_20261015.json `
  --v1-source runs/extraction_generalized_v1_claude_20261015/measured_source.zip `
  --output runs/extraction_case_audit_20261015.json
```

The raw audit contains all 60 records, profiles for the 22 failures, seven
matching reference-guided counterfactuals, additional coverage probes, source
identity checks and primary review labels. Its request layer is blocked during
execution; all checks are local.
