# Empty-result failure follow-up

## What The Saved Candidates Actually Do

All three failed Page Daily module SQL strings from the completed Pendo
candidate can execute on exports of the hash-verified original public database.
All return **zero rows with the18required columns present**. Alias, schema,
table, row-count and round-trip bridge metadata agree with the captured module
bridges. This is a public-source replay, not full proof of every mutable
invocation-time state, a new model run or an official score.

Counts-only source profiling shows5events with5page IDs and5history rows with
5IDs. Joining event page IDs against any of history `id`, `root_version_id` or
`stable_version_id` matches zero rows. The public target declaration requests
metrics over each tracked page's date interval and explicitly names a calendar
spine and page-metrics upstream. An event-driven inner join is not evidence
that the requested entity/date universe is empty. Neither an invented ID map
nor arbitrarily removing predicates is justified by these counts.

The earlier captured Binder Error is real but not a complete explanation of
the failures. The chosen saved SQL and an intermediate attempted repair must
not be conflated. Do not report all three modules as syntax failures.

## General Feedback Repair

Hybrid failure aggregation previously exposed only a generic repair-rejected
message in the module tool failure. It now preserves bounded phase evidence:

- A successful fast execution with zero rows is `executed_empty`.
- A repair with no verified result is `unverified`, not an inferred zero-row
  execution. Failed default/preview objects cannot establish execution.
- Phase SQL hashes keep observations attached to their own candidates; only
  the selected SQL is forwarded, in full up to12,000characters or hash-only.
- No source rows are copied. No SQL is rewritten, accepted or submitted by
  this evidence helper. Existing row-count policy and model allowance remain
  unchanged, and successful results are unaffected.

The module adapter forwards the evidence to the normal repair handoff and
records it. A real Entry/native-execution test with scripted model output and
simulated unsuccessful SDK repair proves that zero-row evidence reaches the
caller without overwriting its previous model. This is control-flow coverage,
not proof that a real model will correct the population error or save tokens.

## Regression Boundary

The modified-helper and real Entry/module tests pass18/18. A wider49test
selection found48passes and one membership-role test failure:
`test_role_bridge.py::test_explicit_subset_membership_uses_a_semi_join_without_model_repair`.
The same test also fails when explicitly activating the immutable pre-change
Pendo product snapshot. It is a pre-existing issue, not grounds to relax the
test or silently report the wider suite green. A subsequent investigation found
and fixed an execution-source selection bug that omitted SEMI/ANTI operands;
see `extraction_membership_execution_fix_20261026.md`. The existing assertion
now passes without weakening its membership or model-call requirements.

No API or quota call was issued in this follow-up. No further paid Pendo attempt
was launched. Formal scores remain18confirmed/62; the separately authorized
paid pair remains0/1in both arms with$0.379268observed movement.

## Evidence

- `runs/spider33_20261026/pendo_public_contract_pair_r1/failed_module_sql_replay.json`
- `runs/spider33_20261026/pendo_public_contract_pair_r1/empty_daily_population_audit.json`
- `src/tableflow/extraction/core/failure_evidence.py`
- `packages/tableflow-bench/extraction/tests/test_failure_evidence.py`
- `packages/tableflow-bench/extraction/tests/test_module_output_contract.py`
