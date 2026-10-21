# Remaining Extraction Error Cases

Scope: the final `format_adaptive60` run, scored 46/60. Analysis is offline;
no additional model requests were made and no runtime code or scores were changed.
Reference mappings were inspected retrospectively for diagnosis only.

## Latest Candidate Audit: record_guarded60

The latest candidate stopped scheduling after one 90-second API ReadTimeout.
Its snapshot has 30/60 completed tasks: 22 correct, seven executable but wrong,
and one transport failure. This is NOT a completed 60-task score and does not
replace the 46/60 complete reference. Offline replay reproduced all 30 stored
scoring decisions, with zero model calls and no score changes.

Primary causes, one bucket per failed record:

| Cause | Count | Concrete evidence |
| --- | ---: | --- |
| Field/source semantic binding | 3 | Apartment l2 projects a numeric noise column instead of facility labels and filters room count instead of bedrooms; museum l2 projects a numeric field as hours; entrepreneur l2 projects investor-name text instead of joining to people. |
| Output multiplicity / ranking scope | 3 | Apartment l3 adds DISTINCT, collapsing Gym/Cable TV/Gym to two rows; complaint l0/l1 find the cheapest product but return six related staff rows rather than the reference's single final joined row. |
| Entity membership replaced by a text proxy | 1 | Royal-family l3 uses LIKE '%king%' and accepts 'parking' rather than following the royal-family membership relation. |
| Transport failure | 1 | Complaint l3 has no SQL/result because the API read timed out after 90 seconds. This does not establish a model-answer failure or the upstream cause of the timeout. |

Five of the seven semantic failures were accepted directly by the fast path;
the other two were accepted after SDK repair of an empty result. Thus the
acceptance gap is not mostly invalid SQL: executable, nonempty results with
required aliases can still bind the wrong semantics. Current rejection checks
largely test execution, emptiness, and output-column presence. DISTINCT without
an explicit uniqueness request is advisory, not a hard rejection. The local
record-role bridge validates supported relationship corrections, not all output
fields or ranking/multiplicity decisions.

On the exact same 30-task intersection, the complete reference also got 22
correct. The candidate gained parts l3, royal-family l2, and entrepreneur l3;
it lost complaint l1 and entrepreneur l2, plus the complaint l3 timeout. This is
a paired observational comparison, not a randomized causal estimate. It shows
local gains and regressions, not a demonstrated aggregate improvement.

The separate field_plan5 pilot subsequently finished 3/5 with all five SQL
executions successful and mean latency 54.66 seconds. It corrected entrepreneur
l2 but still chose wrong apartment l2 fields and an engineer ID as other_details
in l3. Adding a planning request is therefore not a general solution to missing
field semantics; this pilot cannot be merged with the main run's successes.

Low-cost priorities supported by these observations:

1. Preserve a compact field-role contract: entity key versus attribute, expected
   output meaning, and predicate meaning. Use independent observed metadata or
   record correspondence rather than plausible values alone.
2. Check output grain and membership independently of SQL executability. Do not
   unconditionally add LIMIT or remove DISTINCT based on a reference answer;
   singular requests, ties, and duplicate policy need an explicit user contract.
3. Reject a membership replacement based only on substring matches when a
   supported entity relation is available. Require evidence before accepting
   a nonempty repair as semantically recovered.
4. Keep unidentified all-null columns and question/reference conflicts visible.
   Do not fabricate NULL or insert unasked-for predicates to pass the scorer.

Evidence: `runs/extraction_goal52_20261019/record_guarded60_error_audit.json`,
the immutable candidate's records/config, and `field_plan5/records.jsonl`.
This audit itself made no paid requests and changed no extractor runtime code.

## Complete Reference Analysis

## Population

All 14 failed variants execute and return nonempty results. They come from nine
question families, not 14 independent business questions. There are no remaining
task-level infrastructure failures in this population.

The following categories assign one primary cause per failed variant; several
variants have secondary causes.

| Primary category | Failed variants |
| --- | ---: |
| Source / relationship / entity-population selection | 5 |
| Physical output or predicate field binding | 3 |
| Final-result cardinality / tie interpretation | 2 |
| Question versus reference contract conflict | 4 |

## Case Inventory

| Task suffix | Observation | Primary diagnosis |
| --- | --- | --- |
| apartment_rentals__01238/l2 | Filters `field_441`, which is room_count, rather than bedroom_count (`k2`). Returns seven rows instead of three. | Predicate field binding |
| apartment_rentals__01238/l3 | Uses readable copies, invents arithmetic key offsets, and compares a shifted bedroom_count in the fifteen-thousand range to 4. Returns all seven facility rows. | Source selection and unsupported transformations |
| assets_maintenance__03144/l3 | Uses a copy containing `ZZ_middle` instead of the reference entity label `middle`. | Source selection; stripping ZZ is not a general fix |
| cre_Theme_park__05916/l2 | Uses numeric noise `MUSEUMS.extra_372` as opening hours, returning 817/269/684. The reference opening-hours column is null. | Output field binding with insufficient semantic evidence |
| cre_Theme_park__05921/l2 | Joins the correct entity population but projects numeric identifier `k0` as Royal_Family_Details. The intended details field is null. | Output field binding |
| cre_Theme_park__05921/l3 | Searches attraction names for royal/palace/king/etc., matching `parking` through `%king%`. Omits the royal-family membership relation. | Entity-population selection and unsafe substring proxy |
| customer_complaints__05794/l0 | Selects the cheapest product first, then returns six associated complaint/staff rows. The reference selects one row after the complete join. | Final-result grain, not failed SQL execution |
| entrepreneur__02274/l3 | Returns all eight people, without restricting to the six entrepreneur members. | Missing membership relationship |
| epinions_1__01700/l3 | Selects a review copy and joins its review-record `a_id` to item identity, not the review's item FK. Returns orange/avocado rather than orange/cup. | Wrong source and relationship role |
| gymnast__01754/l0 | Both youngest gymnasts are age 20; the model returns both scores. The reference uses ORDER BY Age LIMIT 1. | Tie/cardinality convention is underspecified |
| mountain_photos__03717/l0 | Question asks photo IDs/names; reference projects mountain IDs/names and applies height > 4000, absent from the question. | Question/reference conflict |
| mountain_photos__03717/l1 | Same underlying question/reference conflict. | Question/reference conflict |
| mountain_photos__03717/l2 | Same underlying question/reference conflict. | Question/reference conflict |
| mountain_photos__03717/l3 | Same underlying question/reference conflict; the model also selects a readable photo copy. | Question/reference conflict, with secondary source risk |

## Offline Checks

1. Replacing only the apartment l2 predicate field with the retrospectively
   confirmed bedroom field changes seven rows to three and reproduces the reference.
   This is a reference-guided diagnostic, not a new model success or a runtime rule.
2. For museum l2, projecting any of three different all-null columns
   (`field_706`, `field_110`, `field_6`) through the same correct join passes the
   row-value scorer. Only one is documented as opening hours in the hidden mapping.
   Samples cannot establish which anonymous all-null column has that meaning.
   Fabricating NULL would game the scorer rather than improve extraction.
3. The gymnast query confirms two youngest participants, both age 20,
   with scores 57.649 and 57.398. Returning one requires a tie-selection convention;
   the reference does not make the natural-language answer uniquely determined.

## Confirmed Local Evidence-Selection Weakness

The format-adaptive router currently calls `has_supported_format_bridge` on
the already-truncated eight-edge observation packet. Therefore candidate
presentation truncation also changes routing eligibility.

Public-data-only replay confirmed that three failed l3 variants have qualifying
format evidence before truncation but no such edge in the retained packet:

- apartment_rentals__01238/l3: Apartments.k1 to tmp_b5n7.k0.
- entrepreneur__02274/l3: several eligible possibilities, including people.k1
  to tmp_qscf.k0. Other eligible ID coincidences are not proof of membership.
- cre_Theme_park__05921/l3: data_8xqr.k0 to TOURIST_ATTRACTIONS.k1.

All three used the lightweight route. This is an observable local selection
weakness, not evidence of API failure. Correcting the gate and retaining relevant
bridge evidence may help, but no accuracy gain has yet been measured.

## Next Priorities

1. Separate route eligibility from prompt truncation; preserve necessary bridge
   candidates within a fixed evidence budget. Do not automatically accept every
   eligible overlap as a true relationship.
2. Record concrete semantic concerns: discarded population membership, own-record
   IDs used as foreign keys, unsupported arithmetic key adjustments, and literal
   substring matches used instead of an entity relation. Use bounded diagnostics
   and only evidence-backed repair; avoid blocking all legitimate transformations.
3. Prefer datasource documentation and explicit uncertainty for anonymous/all-null
   fields. Do not substitute arbitrary nonnull columns or constant NULLs.
4. Declare tie/output-grain policy independently of reference answers. Audit the
   photo question before using it for publication claims; preserve the original
   46/60 score and denominator in this experiment.

Evidence: `runs/extraction_goal45_20261018/format_adaptive60_audit.json` and
the final run's `records.jsonl`. No paid evaluation was started by this analysis.
