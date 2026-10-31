# Pendo public-constraint diagnostic

## Result

The separately authorized fixed Pendo off/on pair is closed. Both arms used the
same frozen product and base harness,20shared upstream requests, no grace and
no retry. Only the declared public-output-constraint adapter was enabled in
the candidate. The later dependency-parser change was not added to either arm.

| Metric | Constraints Off | Constraints On |
| --- | ---: | ---: |
| Requests started/closed | 20/20 | 20/20 |
| Submitted candidate | 1 | 1 |
| Official whole-task correct | 0 | 0 |
| Task elapsed time | 294.73 s | 377.13 s |
| Reported input tokens | 70,918 | 279,176 |
| Reported output tokens | 9,322 | 15,476 |
| Module invocations | 5 | 5 |

All40requests returned HTTP200 with known usage; none exceeded the20-call
per-arm limit. Final observed account movement was **$0.379268**, below the
authorized$3stop threshold. This is account movement, not a per-request invoice.
No model process remains live, and no retry or expanded run was launched.

This diagnostic does **not** demonstrate a quality gain. It does not update the
existing18confirmed/62whole-cohort result or establish33%accuracy.

## What Was And Was Not Exercised

Both final Guide tables had3rows and passed the declared non-NULL/unique key
requirements. The candidate recorded one passing contract check and **zero
rejected-candidate packets**. Consequently the new repair-feedback path was
not exercised by this paid test; its offline tests are not a substitute for
an observed model repair. A structural pass is not semantic correctness.

The off arm materialized all three missing model tables. The on arm failed
three attempts to generate the page daily metric model and ultimately submitted
a database without that relation. Its captured model contexts contain a real
Binder Error referencing `timestamp` outside the available input scope. Neither
model/SQL failure is a gateway HTTP failure. The logs do not prove this is the
only cause of the whole-task mismatch.

## A Separately Reproduced Adapter Bug

The off arm also encountered a genuine local false rejection: an already
executed candidate used correlated `generate_series` for a date spine, but the
writeback source rebinder treated that built-in function as an unexposed table.

After the paid pair closed, the archived old function reproduced the exact
rejection. A narrow post-run patch now preserves pure numeric/date series with
literal/column/cast/arithmetic arguments. Unknown physical sources, file readers
and unsupported functions are still rejected. No business SQL is rewritten.
The same saved candidate then executes read-only against the hash-verified
original public database, returning45rows and all18declared output columns.

This proves removal of a real adapter false rejection, **not** a rescued task or
a new model score. It was not used in either paid arm; original results and
frozen runtime archives are unchanged. The old preflight hashes intentionally
do not certify this post-run working-tree revision for future paid execution.

## Decision

Do not promote public constraints as a demonstrated accuracy improvement or
automatically expand this experiment. Keep the general feedback/identifier
safety mechanisms as opt-in work, and retain the narrow rebinding compatibility
fix. Future paid tests need fresh gates and authorization, not reuse of this
one-shot grant. The observed daily-model SQL failure and omitted public upstream
logic are more specific next diagnostic targets than another generic judge.

## Evidence

All artifacts are under
`runs/spider33_20261026/pendo_public_contract_pair_r1/`:

- `paid_authorization.json`, `paid_supervisor_runtime.zip`: exact new grant and
  supervisor snapshot; no reset of the earlier USD20run allowance.
- `diagnostic_summary.json`, `terminal_accounting_audit.json`: official results,
  all40attempts, zero unknowns, cost and per-arm activation counts.
- `public_output_observations.json`: immutable submitted-table observations;
  not a second scorer or generated answer.
- `failure_feedback_audit.json`:40hash-verified sent request snapshots and
  concrete execution-error evidence.
- `local_series_rebinding_replay.json`: old/new adapter hashes, original SQL
  hash, actual rejection and zero-API read-only replay.
