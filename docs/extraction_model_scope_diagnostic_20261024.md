# Model scope, output shape, and source-content quality

## Closed real-model observations

This continuation used exactly four real requests, all HTTP200 with known
usage. The first fixed comparison used three requests within its four-request
cap. A separately recorded adaptive follow-up used the remaining one request,
with a hard one-request limit and no retry. Neither is a whole-task evaluation.
All variants use the same four pristine official source relations and the
same full public project objective. The historical faulty invocation had11
relations after earlier DBT work, so these are not exact replays of that state.

| Module variant | Requests | Rows | Columns | Observed source choice |
| --- | ---: | ---: | --- | --- |
| Legacy proposal route |1 |109 |7, missing category_id | Program/drama/comedy/docuseries records |
| Explicit three-column interface |2 including repair |109 |3 requested columns | Same program records, not a lookup |
| Scoped model intent plus interface |1 |14 |3 requested columns | Original category source |

The scoped follow-up quoted the public description exactly: Netflix original
program categories and their1:1 mapping with category IDs. It did not supply
reference SQL or evaluator data. The description is in an earlier root
`models` block shadowed by a later YAML key. The experiment reads it as public
reference text with provenance; it does not merge ignored YAML into an active
DBT output contract or alter public files.

The first comparison's observed account decrease was USD0.044750. The one-call
follow-up was USD0.054804. Their non-overlapping observation windows sum to
USD0.099554, with last observed availability USD194.232998. Known input/output
tokens total44792/14888. One response reported11254 completion tokens despite
requested max_tokens8192; request caps are not hard provider billing guarantees.
No further model calls or paid retry occurred after these four requests.

There was a separate USD0.110384 decrease between the previous transport-failed
trial's final snapshot and this continuation's first snapshot, before these
new requests. Its attribution is unknown, possibly delayed billing or other
activity. It is retained in cumulative account movement and must not be called
zero cost, a new local request, or proof of credential leakage.

## The important counterexample

Column enforcement did not establish business correctness: the109-row result
contained the requested names but still represented program-level rows. The
new scoped request changed that source choice. Offline comparison on actual
inputs found exact multiset agreement between its14-row result and the
unmodified public starting model SQL. That is implementation agreement, not
official task correctness or proof of useful business data.

The original category source contains14 rows: seven NULL category values and
seven non-NULL values, all navigation text: Main page, Contents, Current events,
Random article, About Wikipedia, Contact us, Donate. The derived category_id
is NULL in all14 rows. This is strong evidence that this source does not contain
the Netflix category content requested, but does not locate the upstream
ingestion fault or establish a defect in the complete benchmark/gold suite.

Thus neither executable SQL, the right column names, a plausible table name,
nor agreement with existing public code alone proves business correctness.
The diagnosis does not authorize replacing data, dropping this task from the
fixed62, inventing IDs, choosing an empty answer, or changing the official scorer.

## General implementation changes

An optional `model_intent` is now carried from the project planner to the real
ExtractionEntry request. It describes the current model purpose/entities/grain.
The original project objective remains available as explicitly labelled
background documentation, rather than competing with the current-model request
in the main question. Public contracts, inputs and source code remain visible.
No extra generation call is required. Missing intent retains legacy behavior;
the default proposal route is not silently switched to a new architecture.

Intent is caller-provided text, not independently verified business truth. The
implementation rejects invalid/empty/oversized values rather than truncating
them. Deterministic requirement extraction does not promote background-only
ordering/filtering instructions into current-model constraints.

The product now observes completely NULL explicitly requested outputs even
for CTE/complex queries. Feedback is bounded to four columns, passes through
the module tool result, and states that NULL may be intended. It neither adds
a NOT NULL rule nor rejects SQL, changes rows, fills values or initiates an
extra model request. A real Entry integration test verifies one generation
still succeeds unchanged while emitting the observation.

All production changes are domain-independent: there are no Netflix names,
Wikipedia string filters, expected row counts, task IDs, gold rules or SQL
answers in these implementations. Task-specific setup remains in the diagnostic.

## Evidence and limits

- `projection_entry_r1`: fixed two-variant Entry diagnostic, raw requests,
  completions, module packets, outputs, runtime archive and cost observations.
- `projection_scope_one_r1`: separate one-call adaptive intent diagnostic.
- `projection_public_reference_r2.json`: zero-API public-code comparison and
  source/null profile. Original input hashes were unchanged.
- Cumulative accounting:3238 starts/3238 terminal, zero unfinished,10 historical
  HTTP/unknown-usage records; observed historical movement USD62.002870 spans
  overlapping experiments and is not this continuation's cost.

Fresh formal evidence remains17 confirmed correct out of fixed62, with three
transport-unknown outcomes. No diagnostic is merged into it. The33% target
is unachieved, and no new large cohort is authorized or running.

The next useful evidence is a tiny complete-workflow comparison with scoped
intent and the returned source-quality observations, not another column-only
rollout. It must preserve the fixed cohort, input data, shared20 request policy
and truthful attribution of source reuse versus new SQL reasoning.
