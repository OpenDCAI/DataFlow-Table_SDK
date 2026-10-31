# Evidence-enriched selection and saved-project counterfactuals

## Outcome

Neither experiment supports replacing the established 16/62 default or claiming
30%/33% accuracy. They are diagnostics, not a new complete agent evaluation.
No full selector pass or SQL-regeneration experiment was launched afterwards.

## Zero-model caller-plan counterfactual

Six archived tasks were selected by a single successfully saved module call
and a compilable literal plan, not by correctness. For supported cases, both
SQL alternatives were frozen before scoring. Fresh copies of the original
public project ran the same saved DBT command, with only that model SQL changed.
Source hashes, physical source-bridge observations and final saved SQL identity
were checked. The baseline had to reproduce the old official score.

| Task | Baseline reproduced | Literal caller plan |
| --- | --- | --- |
| mrr001 | Incorrect | Incorrect |
| quickbooks003 | Incorrect | Incorrect |
| retail001 | Incorrect | Incorrect |
| shopify002 | Correct | Refused: fifteen explicitly required outputs missing |
| qualtrics001 | Not scored in this diagnostic | Refused: explicit preparation contract incomplete |
| salesforce001 | Not scored in this diagnostic | Refused: explicit preparation contract incomplete |

The first script run exposed a report-shape comparison error and unsupported
file-binding handling; those records remain preserved in r1. Corrected r2
reproduced the first three baselines. Shopify's public required-name list
repeated price_rule_id. Repeated required names are idempotent membership
requirements, not a request to invent duplicate output columns. Generic tests
now cover that behavior. The isolated r3 Shopify continuation then reproduced
its baseline and correctly detected the caller plan's missing outputs.

Optional inputs that the SQL does not use no longer falsely block reconstruction.
Optional inputs whose definitions would actually be needed remain unsupported;
they are not guessed. There were no model/API calls or formal-score changes.

Evidence: `runs/spider33_20261022/declared_counterfactual_r2/report.json` and
`runs/spider33_20261022/declared_counterfactual_r3/report.json`.

This argues against promoting unconditional caller-plan execution: the caller
can already be wrong or incomplete. The existing opt-in route retains its
execution/output-contract fallback and is not enabled by default.

## Four paid evidence-enriched selector diagnostics

The user approved the small diagnostic and asked that future similarly small
experiments not require repeated questions. This execution retained the stated
four-call cap, no SQL generation, no retries and durable start/completion ledgers.
That preference does not justify automatically expanding to a costly full run.

The same saved A/B artifacts were supplemented with:

- Read-only observations of final candidate input/output schemas and row counts.
- Complete public upstream SQL only when its hash matched the captured dependency.
- Explicit missing/ambiguous/over-budget statuses instead of guessed evidence.
- A warning that explicit joins are not intrinsically better than projection
  from an already prepared upstream relation.

The generic observation helper never executes the candidate SQL string. It
uses one local read-only DuckDB connection, disables external access, observes
at most four relations in this diagnostic and bounds each count query to 2s.
It exposes no cell previews, expected answers or correctness labels. Observations
refer to the final saved candidate, not necessarily invocation-time inputs.

Cases were deliberately selected from prior selector errors. This is post-hoc
diagnosis, not an unbiased four-task estimate or a modification of the 62-task
benchmark result.

| Case | New selected answer correct | Default correct | Observation |
| --- | ---: | ---: | --- |
| shopify002 | 0 | 1 | Still preferred explicit join/aggregation over the correct prepared relation |
| xero001 | 0 | 0 | Inferred an unsupported complete account-by-month population |
| quickbooks003 | 1 | 0 | Selected the correct saved alternative this time |
| marketo001 | 0 | 0 | Proposed alternative failed the unchanged literal-quote gate |

The new result is 1/4, equal to the default's 1/4 on these cases: one rescue
and one regression. Independent judge rollouts differ, so the rescue alone is
not causal proof that the new evidence helped. Citation checks are not weakened
after inspecting labels. There is no support for paying for a full expansion
of this selector configuration.

| Accounting / integrity | Value |
| --- | ---: |
| Actual request starts / terminal completions | 4 / 4 |
| HTTP errors / unknown usage | 0 / 0 |
| Input / output tokens | 69,830 / 1,081 |
| Observed account deduction | USD0.057942 |
| Last observed account balance | USD211.410196 |
| SQL-generation calls | 0 |
| Actual request bodies hash-verified | 4 |

Account deduction is an observed interval, not an invented per-token invoice.
The last balance is a historical snapshot, not a new live balance check.
All source/runtime and actual request-body hashes passed the terminal audit.
The run is terminal with no active model jobs. The specific four-call diagnostic
is closed; its outcomes are not merged into a historical best-of result.

Evidence: `runs/spider33_20261022/portfolio_evidence_diagnostic_r1/`, including
`diagnostic_report.json`, `terminal_audit.json`, `billing.json`, raw replies,
frozen packets/runtime and all attempt/usage ledgers. The cumulative ledger now
has 2,314 starts and 2,314 terminal records, including the earlier five unknown
or HTTP-error events. All those earlier events remain accounted, not zeroed.

## Verification and next direction

The combined focused suite passes 219 tests. New coverage includes read-only
observation, no cell-data leakage, CTE versus physical relation identity, dynamic
reader refusal, ambiguity, count/evidence budgets, counterfactual provenance,
and repeated required-name semantics. Defaults and formal results are unchanged.

The evidence does not support more holistic text judging or merely preserving
the initial SQL. The next useful diagnosis should locate concrete source,
join-multiplicity, filtering and aggregate-value errors before adding another
paid strategy. Such observations must distinguish an actual execution property
from an inferred business requirement; they cannot automatically authorize
deduplication, zero-filling or a changed population. The 33% goal is unachieved.
