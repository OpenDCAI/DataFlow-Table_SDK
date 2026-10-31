# Complete-connector Spider paired diagnostic

## Result

The user authorized one task, two profiles, at most20 actual model requests per
profile and40 total. This diagnostic completed on2026-10-22, Asia/Hong_Kong,
using tickit002 from the existing fixed62-task cohort. Both profiles submitted
artifacts and received an official isolated DuckDB-match score without errors.

| Profile | Official correct | Submitted | Actual model requests | End-to-end latency |
| --- | --- | --- | --- | --- |
| Control: prefix context, all sources | 0/1 | 1 | 19 | 231.41 s |
| Treatment: input-aware context, logical inputs | 0/1 | 1 | 20 | 327.76 s |

The treatment did not demonstrate a quality gain and was about42% slower on
this task. Do not expand it to another paid cohort on this evidence. This is a
single targeted diagnostic, not a new62-task result. The established complete
fixed-cohort best remains16/62 (25.8%); the33% goal is not achieved.

## Fairness And Actual Call Boundary

Both profiles began from clean isolated copies of the same public task, used
the same current frozen Extraction source, model claude-sonnet-5, enhanced52
flags, candidates off, common8192 generation allowance, no grace and no paid
retries. Their20-request budgets jointly include outer project actions, module
generation, internal fallback and failed calls. Redirects and transport retries
cannot multiply a counted dispatch. The queue had exactly two jobs, no relaunch
or recovery pass, and the39 requests were all completed. The remaining one
authorized request was not reassigned to another probe.

The treatment combines two policies; this experiment does not isolate their
individual causal effects. Original task YAML defects were exposed equally;
each agent handled public metadata within its ordinary budget. Both completed
the real formal project connector, including current project contracts and
explicitly untrusted caller SQL proposals. It did not use the earlier cached
module-only fixture or reuse historical answers.

All six actual Entry request packets have verified hashes and preserved context.
The treatment supplied14 listings fields and13 events fields. Both its first
and last listings generation used the staging users relation, not the curated
seller relation. Contract snapshots and actual
generated SQL are retained for each call. The control invoked the module twice;
the treatment invoked it four times. All calls shared the same fixed budget.

The69 frozen runtime files passed hash verification and were archived after the
run, before any new runtime editing. Official scorer behavior was unchanged.

## Failure Localization

Read-only post-hoc checks found:

- Both submitted events tables contain8659 rows, matching the reference count;
  the checked official named-column multisets showed no exact differences.
- Both listings tables contain189339 rows, versus177417 in the reference. This
  is a result-population error, not a missing submission, infrastructure failure
  or remaining field-name mismatch.
- The public `int_sellers_extracted_from_users.sql` defines sellers through sales
  joined to users. The treatment never selected this relation in this run; its
  first and final listings proposals and actual request packets used staging users.
- In the treatment's submitted database,11922 listings belong to users outside
  that public seller population. The remaining177417 rows equal the reference
  row count. This strongly localizes the population discrepancy, but a matching
  count is not proof that a repaired query would pass all value checks.

No candidate was filtered, rewritten, rescored as a repaired success, or fed
reference counts. The public-membership SQL was executed read-only for diagnosis
after the experiment ended. The control did not materialize the same staging
relations, so the equivalent membership count is explicitly unavailable there.

The initial scoped query retained unmatched rows with LEFT JOINs; subsequent
repair changed JOIN types without correcting the initial use of all users.
Preserving a chosen input graph cannot repair an incorrect initial entity choice.
Further work must improve caller-supported semantic source selection, rather
than blindly forcing INNER JOINs, copying hidden counts or weakening tests.

Correction on2026-10-23:the earlier narrative mistakenly mixed this run's input
history with a preceding cached-plan diagnostic that did use curated sellers.
The raw request snapshots, generated artifacts, official scores and membership
counts were not wrong and were not overwritten. Those authoritative snapshots
show staging users on both listings writes; the claimed mid-repair source switch
is withdrawn. A broader literal-reference audit found no such derived-to-ancestor
replacement pattern in the inspected histories; its conservative limitations
mean this is not proof that all possible semantic drift is absent.

The offline reconstruction of the outer input-definition packet matches the
formal preflight's SHA256 exactly. The curated seller definition is its first
record, complete and untruncated; the packet occupies4251 of4500 allowed
characters. Thus the definition was not simply dropped by that retrieval step.
This reconstruction does not prove model attention or replace an unavailable
raw HTTP payload trace. The actual inner Entry packets, however, explicitly
expose only listings/events/venues/categories/users in both listings calls.

This identifies a two-stage limitation worth testing:the outer planner can
ignore a relevant definition, then the inner module lacks that alternative
physical input and cannot independently select it in logical mode. A bounded
late-discovery path may address that limitation; locking the first plan would
instead lock in this incorrect initial source choice. Neither architectural
hypothesis has yet demonstrated an accuracy gain. No new product restriction
or extra paid experiment was added from this audit.

## Cost And Accounting

- Model requests:39 started /39 completed; zero HTTP errors and zero unknown-usage
  responses. Provider-reported input/output fields:3676327/24365, with2919075
  cached-input tokens reported. These are not independently verified prices.
- Initial run account balance:USD235.119742. Final observed balance:USD234.031530.
  Observed run debit:**USD1.088212**, at the existing500000 quota/USD conversion.
- Between the prior four-call diagnostic's final snapshot and this run's initial
  snapshot there is a separateUSD0.012120 account delta. Its attribution is
  unresolved; snapshot settlement timing or other account activity is possible.
  It is retained, not assigned to invented requests or treated as API-leak proof.
- Cumulative investigation ledger:1377 started /1377 completed, with the existing
  four historical HTTP errors/unknown-usage records preserved. Earliest-to-latest
  observed account delta:**USD22.204338**, including the unallocated interval.
  Do not add overlapping pilot account deltas together.
- No additional paid calls, automatic expansion or reuse of the leftover request.

Evidence:
`runs/spider33_20261022/formal_handoff_pair_r1/`.
The principal artifacts are `pilot_report.json`, `pilot_accounting.json`,
`formal_pair_integrity.json`, `offline_error_diagnosis.json`,
`terminal_audit.json` and `terminal_runtime_evidence.zip`, plus per-request
write-ahead/completion ledgers and actual module request packets.
