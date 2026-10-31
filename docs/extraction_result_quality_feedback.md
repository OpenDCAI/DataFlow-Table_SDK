# Bounded Result Quality Feedback

## Evidence And Change

The2026-10-23 authorized input-catalog replay could expose and select a better
public input, but still retained unmatched rows. Its saved results had partially
missing descriptive values. The previous null-origin check returned no report
for either result because it required an entire output column to be NULL.

`inspect_null_origins` now observes partial missing values in at most four direct
column projections from the right-hand side of a LEFT JOIN. It reports only
column/alias names and counts over the returned result. It does not decide
whether those values were NULL in the source or came from unmatched rows.
Complex lineage, ambiguous output names, expressions and other join types are
not guessed. Existing all-NULL diagnostic probes remain separate.

Partial observations use the already materialized result: no additional SQL,
model call, source export, hard validation failure or automatic repair is added.
Rows, duplicates, NULLs, SQL and optional-relationship semantics are unchanged.
There is additional local counting work; no benchmarked speed claim is made.

The project connector now returns bounded quality feedback from the selected
SQL's history to its caller, rather than dropping it after a successful write.
Discarded-query observations are not attached to the final query. This makes
observations available for the caller's next normal action within its existing
request budget; it does not require another action or extend the budget.
Feedback can slightly increase that subsequent request's input tokens.

This mechanism is independent of dataset names, reference answers, row-count
targets and business-specific join rules. A warning is not proof of a wrong
answer: optional relationships and genuine source NULLs may be intended.
It never authorizes automatic filtering, filling NULLs or changing JOIN type.

## Verification And Limits

101 offline tests passed, including partial source NULLs mixed with unmatched
rows, bounded counts, unsupported lineage, ambiguous aliases, stale-query
feedback rejection, previous all-NULL checks, catalog/output-contract regression,
and a real Entry/native/project-write round trip with only the model stubbed.
That round trip preserves both matched and unmatched rows and makes one mocked
generation call, not an added repair call.

`runs/spider33_20261022/partial_join_feedback_probe_r2/report.json` compares the
old frozen checker with the new checker over both immutable saved real outputs.
Old reports were empty. New reports identify partial venue/seller missing values.
Both artifacts remained byte-for-byte unchanged. The probe reads no gold or
scoring metadata and makes zero model/network/additional SQL calls.

This establishes diagnostic visibility and feedback transport, NOT improved
model behavior or a new official success. No additional paid calls were made;
the established full-cohort score remains16/62, below the>=21/62 target.
The closed two-call catalog replay remains immutable. Its strict parent-source
replay guard should reject the newly changed source until a separately reviewed,
frozen experiment explicitly declares the new comparison; do not weaken that
guard or reuse old financial authorization to test the patch.
