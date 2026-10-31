# Public output-constraint investigation

Engineering evidence only. This prototype is not enabled in the ongoing fixed62
Spider run and has no new model-based accuracy result.

## Motivation and actual observations

The current failures increasingly include valid, delivered SQL whose values do
not match the official answer. Public model declarations often specify useful
requirements that the normal module handoff does not currently turn into
explicit output contracts.

The first zero-model audit checked31completed candidates/55generated models.
It found3wrong tasks with publicly declared constraint violations and no
correct-task alarms. The second audit expanded to39valid candidates/73models:
59model checks passed,5violated,8had no unambiguous original interface and1had
an unresolved relation identity. The5violating tasks were all officially wrong:
Flicks,Netflix,Pendo,Provider andReddit. No inspected correct task triggered a
violation. This is post-hoc precision evidence, not5rescued tasks or a validated
repair policy. At the first checkpoint only6correct tasks had strong applicable
constraints; provided-input-only cases cannot be called checked controls.

Concrete first-checkpoint examples:

| Case | Public declaration | Observed candidate defect |
| --- | --- | --- |
| Flicks | Actor rating fields are not NULL | IMDB1264NULLs;TMDB423NULLs |
| Netflix | `updated_at_utc` is not NULL | 24NULLs |
| Pendo | `guide_id` is unique | 25rows participate in duplicate keys |

Read-only Pendo source profiling found5guide-history rows for3IDs and
5application-history rows for1ID. Their raw join produces25rows for3guide IDs,
matching the submitted guide table's cardinality. The SQL directly consumes
both history tables without selecting a source-supported version first. This
is evidence of history-driven fanout, not proof of the correct version policy.
Arbitrary DISTINCT/MAX or filtering actors with missing scores is not an
acceptable generic fix; it could change the requested population or values.

## Implemented opt-in route

`PublicOutputContractWorklistGenerator` snapshots only original public model
declarations before any agent edits. It translates supported hard requirements
into the existing generic `ExtractionEntry.extract(output_contract=...)` API.
The SQL generator sees them in its normal context. The normal deterministic
output check surfaces a violation to the existing repair handoff; it does not
rewrite SQL, fill NULLs, delete rows or grant more model calls.

No extra planning/judge call is required when a result already passes. All
generation and repair would remain under the same shared20 request limit.
Caller-supplied contracts are preserved, task-local additions are discarded
after each run, and the original contract mapping is restored even on failure.
The existing frozen candidate is unchanged.

The adapter deliberately does not harden warning, conditional, custom or
disabled tests. It does not infer uniqueness from a column called `id` or from
descriptive text. SQL NULL semantics make composite-key translation unsafe
unless every component is explicitly non-NULL; unsupported cases are recorded
rather than silently reinterpreted. SQL/Python NaN and collation differences
still require domain validation before production adoption. Passing these
checks certifies neither business semantics nor completeness.

Seventeen focused offline tests cover translation, read-only SQL observations,
quoting, full tool-loop/real Entry handoff and rejection of a duplicate result.
A failing first module hands control back without writing an invalid model or
resetting the request budget. Warning constraints remain nonblocking.

## Statistical and budget boundaries

Two main-run tasks returned modelHTTP504 with unknown response usage. The raw
queue marks their processes completed, but they are infrastructure-unscored,
not valid model errors. Combined and paired reports now explicitly exclude
those outcomes while retaining the original denominator62 and all expense
journals. Genuine agent failures still count as valid zero-score outcomes.

At00:54HK the valid matched subset had36tasks: baseline14correct, candidate16.
Candidate-only passes wereGreenhouse,Lever,Shopify002; baseline-onlyTickit001.
This is net+2in a completion-order subset, not an entire-cohort gain or33% claim.

No paid constraint experiment was started. The original frozen evaluation and
the separately approved one-shot infrastructure recovery have now closed at
the original USD20 observed spending threshold. Valid correct/incorrect answers,
NBA's wall-clock guard and Divvy's offline self-test were not retried. The final
audited result is18confirmed passes/62,55valid outcomes and7unscored tasks;
budget-gate interruptions are not counted as model failures. See
`docs/extraction_worklist_closed_readout_20261026.md` for exact exclusions,
paired quality/latency comparison and final accounting.

The closed read-only constraint audit covers55valid tasks/95models:7violating
wrong tasks, no inspected correct-task alarms,77passed models,10unknown public
interfaces and1ambiguous relation. This remains post-hoc diagnostic evidence,
not7rescues or a paid validation of the constraint prototype.

## Evidence

- `runs/spider33_20261026/public_output_constraint_audit_r1.json`
- `runs/spider33_20261026/public_output_constraint_audit_r2.json`
- `runs/spider33_20261026/pendo_history_fanout_r1.json`
- `runs/spider33_20261026/worklist_paired_checkpoint_0051.json`
- `runs/spider33_20261026/infra_recovery_eligibility_r1.json`
