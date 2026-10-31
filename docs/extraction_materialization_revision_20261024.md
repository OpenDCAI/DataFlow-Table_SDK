# Materialization revision safeguards

## Evidence and scope

The fresh fixed62 run finished with 17 confirmed correct, 39 submitted wrong,
three agent non-deliveries and three unknown transport outcomes. This work
does not change those records, combine historical successes, or claim 33%.

Offline inspection of captured successful tool outcomes found at least five
tasks with source writes after the last observed effective DBT run, followed
by the old `candidate_database_already_changed` early return:

| Task | Original correctness | Observed late edit |
| --- | --- | --- |
| activity001 | Incorrect | Aggregate-after output model |
| analytics_engineering001 | Incorrect | Customer reporting model |
| netflix001 | Incorrect | Category staging model |
| social_media001 | Incorrect | Cross-platform rollup model |
| workday002 | Correct | Job overview model |

Evidence: `runs/spider33_20261024/materialization_outcome_audit_r1.json`.
The audit reads actual tool results from saved model requests, not merely the
requested actions. Repeated captures are deduplicated. Failed writes and
identical SQL rewrites do not invent late changes. Final actions can be absent
from captures; these are observed cases, not proof of complete trace coverage.

The Workday success is intentionally included. Applying this rule only to
wrong tasks would be outcome-based selection. Refreshing the latest SQL can
raise or lower the score: Netflix's final SQL changes the category mapping
into unfiltered UNION ALL branches, and Activity's final SQL reads its previous
generated result. A consistency repair does not repair those SQL semantics.

## Implemented behavior

- Successful structured DBT execution saves source/database revision hashes
  outside model prompts. Later edits invalidate that checkpoint, including
  edits that restore the initial source bytes.
- A selected or optioned command cannot certify all modified project models.
  Its coverage remains unverified and receives one conservative local refresh.
- Model-only changes refresh the changed model paths and descendants. Broader
  configuration, macro or deletion changes use an unfiltered build scope.
- The latest attempted command's variables/target are retained even when that
  attempt failed; the options of an earlier success do not silently replace it.
  Selection filters are replaced, not applied on top of the refresh scope.
- `build`-specific options stay on `build`; CSV changes use `build` so seeds are
  refreshed. Merely running `dbt run` cannot certify an edited seed file.
- A failed or empty materialization does not submit the older database as the
  latest SQL's result. Public test failure is tracked separately: fresh DBT
  execution artifacts must prove every required model/seed output succeeded
  before such a candidate can be submitted for official scoring.
- Task-local checkpoint, invocation and action state are reset. Action history
  remains available if a later model request raises a budget error.

This is a harness-level consistency fix, not a new SQL reasoning algorithm or
an answer-specific patch. It uses file revisions and local build outcomes, not
task IDs, gold SQL, scorer labels or known successful answers. Model steps,
generation caps and official scoring rules are unchanged.

Legacy CLI executions that expose no structured checkpoint remain explicitly
unverified; a changed database alone is not relabelled verified. This patch
does not assert a complete provenance monitor for arbitrary shell executions.

## Verification and cost

Real local DBT integration verifies an upstream SQL change, downstream refresh,
and an updated seed flowing into the final downstream result. Unit coverage
also includes reverted source, failed finalization, selective builds, failed
variable overrides, command options and exception-time action retention.
No model generation, new task scoring, paid retry or balance query was used.
Additional evaluation API cost is zero; fresh model accuracy after this fix
remains unverified.

The subsequent uniform five-case replay is complete: 1/5 before and1/5 after,
with no API calls. It does not improve the formal17/62 result. See
`docs/extraction_materialization_replay_20261024.md` for the negative result and
the additional prepared-baseline/execution-artifact safeguards.

The completed run's original runtime is retained under
`runs/spider33_20261024/provided_validation_r2/runtime_snapshot/`. All 203 files
match its pre-existing SHA256 lock. The receipt explicitly records that two
files were reconstructed by reversing only the known post-run edits; their
bytes match the original lock. Completed reports verify that archive, while
live reports must still verify the current runtime. This preserves reproducible
old results without blocking subsequent development.
