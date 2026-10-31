# Spider extraction improvement, 2026-10-22

## Acceptance

- Fixed cohort: the same 62 valid tasks in the completed paired comparison.
- At least 21/62 official correct in a fresh, frozen-version run (33.87%).
- No historical best-of union, gold-based candidate selection, or task-ID rules.
- Every attempt, including failed or interrupted HTTP calls, stays in the ledger.
- The experiment is benchmark-informed development, not an unseen test-set claim.

## Separate Changes

1. Harness: retire only a pristine, owned ephemeral source binding when the agent
   supplies a real model of the same name. Preserve the physical source and audit
   the removed file hash. This fixes a DBT adapter conflict, not model reasoning.
2. Product performance: memoize identical measured column distributions and prune
   unsupported pairs before expensive coverage calculation. Preserve exact outputs.
   Ten offline combinations match the frozen previous implementation exactly.
3. Product candidate mode, opt-in: generate at most two genuinely different SQL
   interpretations in one response. Execute with the existing read-only contract.
   Retain the primary if results are identical. If both are valid but disagree,
   spend at most one 600-token comparison response using only public evidence.
   Preserve the executable primary on optional comparison failure; mark usage unknown.
   No runtime access to gold, task identifiers, scorer, or history of correct answers.

## Pilot Before Expansion

Three paired tasks: movie_recomm001, playbook002, tickit002. The first two represent
documented association/cleaning and aggregation errors; the last is a previous
correct regression control. This is a diagnostic cohort, not an accuracy estimate.

Both arms use the same new frozen source and enhanced52 quality flags, identical
adapter, 20 actual shared HTTP requests, no grace/retry, 8192 native output allowance,
180-second request protection, 1800-second process watchdog, and unmodified official
scorer. Control disables candidate mode; treatment enables adaptive candidates.

Do not expand automatically. Inspect real module calls, candidate decisions, score
changes, consumption, regressions, and budget pressure first. At least one recovery
of a wrong task without losing the control is needed before extending this candidate
strategy. Otherwise revise or drop it rather than buying another full run.

Pilot quota guard: stop dispatch at an observed delta of 5,000,000 account quota units (~USD10 at
the previously observed 500,000 units/USD conversion). The account delta is not a
per-version invoice. Polling is bounded; in-flight jobs finish and may overshoot
this dispatch guard. Keep unknown request usage unknown. Stop at authentication,
quota, or disk circuit events; never treat them as model-quality results.

## Evidence

- Prior result: 14/62 control, 16/62 enhanced52.
- Offline audit: runs/spider33_20261022/offline_diagnosis.json.
- Old reproduction preserved in continuation_harness_snapshot.zip in the prior run.
- New pilot has its own source hashes, harness hashes, trial configs, request starts,
  completed-request ledger, quota snapshots, SQL artifacts, and official scores.

## Pilot 1 Decision

Both arms submitted 3/3 and scored 0/3. No alternative was generated; this policy
was not exercised and has no demonstrated accuracy benefit. Do not expand it.
117 HTTP calls, 177,253 reported input tokens and 26,330 output tokens; no unknown
usage or HTTP errors. The observed account delta was 122,638 quota units, about
USD0.245276 using the prior quota mapping. This is not a verified provider invoice.

## Focused Revision, Before Any Broader Run

The public movie model description explicitly requests partial title matching;
the executable SQL instead uses lowercased equality. Native and physical SQL regex
literals were checked offline: source rebinding did not alter them.

Add a generic, advisory operator diagnostic for an explicit partial/substring
matching requirement without a matching SQL operator. Ignore negated or quoted
mentions. This is not an automatic wildcard rewrite or a hard rejection: sources
may already implement the operation. In adaptive mode only, permit one constrained
public-evidence review. Validate the proposed SQL with the existing executor,
preserve unrelated clauses, and reject a purported correction that still omits the
operation. Never perform a second comparison if that generation already had one.

Revision pilot: movie_recomm001 only, two symmetric arms and unchanged 20-call
shared limit, no grace. Freeze a separate snapshot. A one-task success is diagnostic
evidence only and does not prove the 33% cohort target.

## Revision 3: Documented Expression Alternatives

Do not rely on a model volunteering ambiguity. In adaptive mode only, trigger one
bounded review for documented conditional logic, windows, multiple relationships
or grouped aggregation. Ask for at most two uniquely located expression edits and
verbatim supporting requirement quotes, rather than another full query. Ignore
reference SQL/proposal fields as sources of business requirements. Validate edits
atomically, retain output aliases, forbid whole-query or statement replacement,
then execute the candidate through the normal read-only and output-contract gates.
Revert on any failure. A generation that already compared two SQL candidates does
not receive a third or another model review. The shared 20-call budget is unchanged.

Revision-3 first pilot is playbook002 only, two symmetric arms, no automatic
expansion. Its small local relations avoid the expensive movie string join and
exercise documented conditional weights and aggregates. Compare candidate
activation, accepted/rejected edits, genuine official scores and account deltas.
Do not infer causality from a different primary generation alone.

## Follow-Up After Revision 3

The review ran three times but returned no edits; both task arms were incorrect.
Do not expand on this evidence. Pilot-3 account delta was about USD0.097044, but
overlapping pilot deltas must NOT be added: cumulative accounting uses the earliest
and latest account snapshots and unique request identities.

Next diagnostic pair set: quickbooks003 and provider001. Add a structural review
trigger for compound filters, and clarify local intermediate population versus
downstream final-result intent in adaptive-mode generation. This uses no task-ID
conditions or fixed accounting/taxonomy rules. Keep the same 20-call limit.

Separately, zero-model-cost replay exposed get_column_values refusing ephemeral
raw bindings. Introspected refs now receive private, read-only view aliases; original
raw relations stay unchanged, and owned private aliases do not become extra module
datasources. Both pilot arms share this adapter fix. The seven previous runtime
files were hash-verified and archived before editing the adapter.

## Revision 4 Observation And Revision 5 Gate

quickbooks003 scored 1/1 in BOTH arms. This does not demonstrate a candidate-mode
gain. Do not attribute a different primary generation to a successful review.

Next bounded pair set: provider001 (previous error) and workday002 (previously
correct regression control). For structurally complex queries require two
constructions of the same documented task in one generation response, rather
than asking for an optional ambiguity. Equivalent observed results keep primary
without an extra request; differing executable results use the existing single
bounded comparison. No third candidate or unbounded self-correction. Keep all
datasources, the 20 shared upstream request budget, no grace/retries and fresh
snapshot/ledger. Do not expand automatically even if this small pilot is positive.

## Resolved Documentation And Corrected Candidate Output Contract

The initial candidate prompt contradicted its own base output contract, which
listed only the original fields and said to omit alternatives. Current adaptive
mode changes that output contract itself. A separate synthetic feature probe used
ONE real request and generated two executable, equivalent, correct SQL queries;
no selector request was needed. This is not a Spider accuracy result.

The public-doc coverage audit found 7 prior incorrect and 5 prior correct tasks with
available referenced docs blocks. The connector now retrieves only those literal
blocks, at most 6000 body characters/24 blocks, without Jinja rendering or network.
Paths/hashes, missing names, ambiguity and truncation are recorded. Descriptions
reach both primary generation and citation-backed review. Both paired arms get the
same expanded docs; do not attribute a shared-input improvement to candidate mode.

Method rationale: CHESS explicitly combines metadata retrieval, schema selection,
candidate synthesis and validation ([paper](https://arxiv.org/abs/2405.16755)).
The doc() reference is a link to reusable business descriptions, not the description
itself ([dbt documentation](https://docs.getdbt.com/reference/dbt-jinja-functions/doc)).
These motivate restoring referenced evidence; they do not prove this implementation
improves accuracy. The native probe and a new bounded real-task pilot are still
required before a frozen, fresh full-cohort run.

## Documented-Input Pilot And Execution-Only Optimization

Next pair set: hubspot001 (previous error, 27 referenced public descriptions) and
quickbooks002 (previously correct regression task). Both arms use the same public
docs and new execution engine; adaptive candidates are the treatment difference.
The corrected output contract has already produced two real candidates in a
single-request synthetic probe. This pilot still cannot establish a 62-task gain.

Execution now loads only statically referenced local datasources, while retaining
the complete available schema and all SQL permissions. Ambiguous/dynamic/catalog
queries and implicit SQLite table discovery keep the original full-loading path.
The query and rows are unchanged. Fifteen offline regressions cover duplicates,
NULLs, quoted identifiers, CTE shadowing, nested queries and conservative fallback.
A synthetic 30-source/one-used-source execution benchmark had equal results across
all three rounds: median full loading 1.1919s, scoped loading 0.0535s. This is not an
end-to-end speed claim and is not counted as an accuracy improvement.

All 281 focused offline tests passed before the pilot snapshot. No automatic
full-run expansion or retries; retain the 20 actual upstream calls and full source
availability. Current cumulative quota snapshots, not sums of overlapping pilot
charges, remain the monetary reconciliation source.

## Frozen Full-Cohort Measurement

The documented-input pilot finished 1/2 treatment versus 0/2 control, with no
control-only success. This small result is not proof of generalization. Offline
binding checks additionally identified six native candidates sharing nonexistent
column references; the 20-call budget was being spent in heavyweight SDK repair.

Adaptive mode now permits one direct error-grounded repair before SDK escalation.
There is no extra candidate review on that repair turn, no HTTP-error retry, and
the global 20 actual upstream-call cap remains unchanged. A controlled real-data
probe replayed one saved bad generation (not a new scored task) and repaired it
successfully with ONE new API request, matching the original source row counts.

Freeze this version and measure all 62 predeclared tasks ONCE, without merging any
pilot/historical answer. Use four isolated workers, 20 shared requests, no grace,
no paid task retries, unmodified official scorer, 1800-second infrastructure guard,
4GB output-disk floor, and 25M account reserve. Stop new dispatch at an observed
7.5M quota-unit delta (approximately USD15); in-flight work may overshoot that soft
guard. Runtime and product hashes are locked; changes stop dispatch rather than
silently mixing versions. Record all requests and final account reconciliation.

The full run, not the synthetic probes or an accumulated best-of, decides whether
the 33% target is met. The scripts cannot declare success from an incomplete run,
request overrun, source-provenance mismatch, changed cohort or runtime drift.
