# Provided-result reuse and the no-model baseline

## Reporting Policy

User decision: preserve official inputs, allow reuse, report a separate no-model
baseline, and distinguish provided-result retrieval from SQL-reasoning gains.
No formal score files or cohort membership have been changed. Historical best
enhanced accuracy remains 16/62 (25.8%); 33% is not yet demonstrated.

## Fixed 62-Task Input Baseline

The exact 62-task manifest from the completed paired experiment was frozen
before scoring. Each original local starting database was submitted unchanged
to the official DuckDB matcher, without an agent, SQL edits, or model requests.
Two local scorer processes were allowed; each had a 40-second watchdog.

| Outcome | Tasks |
| --- | ---: |
| Correct without any agent modification | 8 |
| Incorrect | 53 |
| Unknown: scorer watchdog (`divvy001`) | 1 |

Confirmed baseline is **8/62 = 12.9%**, with an uncertainty interval of
8-9/62 (12.9%-14.5%) due to the unresolved scorer watchdog. It must not be
reported as eight successes out of 61 or as a new agent result.

The eight tasks are `f1003`, `mrr001`, `mrr002`, `playbook001`,
`quickbooks003`, `retail001`, `salesforce001`, and `superstore001`.
All 62 starting file hashes and the historical result file remained unchanged.

Seven previously discovered databases were also independently compared against
range-downloaded entries of the currently linked official `DBT_start_db.zip`:
all seven SHA-256 values matched. This establishes that those seven were not
local agent leftovers. The eighth task above was discovered by the later
full-cohort local audit; do not claim it received the seven-entry remote check.
The remote verification receipt was reconstructed from successful tool outputs,
not a contemporaneously saved raw HTTP log; that limitation is preserved.

Primary source: [Spider2 DBT README](https://github.com/xlang-ai/Spider2/blob/main/spider2-dbt/README.md).
The official setup installs starting and gold archives separately. Gold scoring
remains isolated from candidate construction; no gold SQL is used for reuse.

Evidence:

- `runs/spider33_20261022/no_model_fixed62_r1/{manifest,report}.json`
- `runs/spider33_20261022/starting_source_provenance_r1/verification_receipt.json`

## Implementation

The generic `prepare_provided_relation` helper accepts an explicitly requested
relation identity, observed schema and adapter-attested starting provenance.
It requires opt-in, unambiguous identity, required column coverage, valid source
and snapshot hashes, and a positive round-trip attestation. Its candidate is a
plain whole-relation retrieval, not invented filtering, filling or deduplication.
It does not certify freshness or business equivalence from a matching name.
Callers must establish that reuse is acceptable for their application.

The opt-in DBT adapter mode `initial_snapshot` adds the following boundaries:

- Freeze eligible relations before any project-agent actions, not at first use.
- Match a unique public model contract; retain all original columns and rows.
- Require exact DuckDB types and bidirectional `EXCEPT ALL` row-bag round-trip.
- Restore transport-only types only if the full typed row-bag remains exact;
  lossy HUGEINT-to-Parquet conversions are rejected.
- Bound each capture to five seconds and snapshots to 128 MB total.
- Reject ambiguous identities, contract changes and mutated/missing snapshots.
- Reject volatile or external view dependencies and views in databases with
  unexpanded user-defined functions/macros, including builtin-shadowing macros.
- Keep private snapshots out of ordinary source discovery and agent writes.
- Execute through the real ExtractionEntry using `declared_fallback=False`.
  A rejected retrieval cannot silently issue an extra model request.
- Materialize retrieved results as DBT tables so submitted databases do not
  depend on private workspace files after cleanup.
- Leave non-triggered work on the ordinary model path and unchanged shared
  20-request budget. Default reuse mode is off.

The single-trial and paired CLI expose `--module-provided-relation-mode`.
Offline preflight checks the actual restoration SQL, requirements and public
context, and its policy is part of the immutable preflight proof.

## Diagnostic Replays, Not Fresh Cohort Accuracy

Saved-project counterfactuals reconstruct archived final SQL and DBT commands.
They freeze baseline and reuse candidates before scoring; a historical baseline
must reproduce before any rescue is counted. No SQL is regenerated.

The initial nine-case replay selected tasks whose first captured module request
already exposed its target relation, rather than selecting by their score.
Four cases reproduced an incorrect catalog-policy baseline and became correct
with existing-result reuse: `mrr001`, `quickbooks003`, `retail001`, and
`salesforce001`. Other cases remained incorrect or had incomplete replay
evidence. `f1003` stayed incorrect in the follow-up: reusing just one model does
not ensure other models built by the same DBT command remain correct.

A separate final confirmation rechecks runtime hashes before and after each
case and before publishing; its terminal report, not intermediate logs, is the
authoritative confirmation. Earlier replay artifacts remain as diagnostics,
with their original limitations; they are not overwritten.

Final confirmation is terminal: all four baselines reproduced score 0, all four
retrieval candidates scored 1, all eight DBT runs succeeded, and runtime hashes
were unchanged. Evidence:
`runs/spider33_20261022/provided_results_confirm_r1/report.json`.
The follow-up offline CLI preflight also passed on `quickbooks003`; it exercised
the real typed retrieval and ordinary mocked model path, DBT parse and official
scorer self-match without issuing any model request. The combined focused
regression suite passed **283 tests**.

Do not add these rescues to 16/62: the catalog-policy replay uses a different
set of saved generations, and the new retrieval path has not completed a fresh
62-task rollout. Even a future full-task gain from reuse must remain separate
from improvements in deriving new SQL.

## Cost and Next Verification

All starting-input scoring, retrieval tests and saved-project replays above
have **zero model requests and zero API cost**. The separate aggregate semantic
diagnostic earlier on this date used one request costing $0.003920; it is not
part of the retrieval experiment. It exposed a genuine population-filter error
but did not rescue its whole task, so it is not promoted by this result.

Any later paid rollout needs its own frozen policy, full attempt ledger and
declared budget. This evidence does not authorize an expensive automatic cohort
run or establish the 33% target.
