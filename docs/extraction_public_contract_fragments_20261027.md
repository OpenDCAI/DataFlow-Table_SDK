# Compatible Public Metadata: Isolated Repair

## Finding

The saved first Airbnb module request from the infrastructure-recovery pass has
an empty `public_model_contract` and null `required_columns`. This was reproduced
offline against the untouched public project, not inferred from a wrong answer.

The original `models/agg/agg.yml` describes `daily_agg_reviews` and its four
output fields. `models/schema.yml` separately declares tests for two of those
fields. The adapter's `model_contract` returns an empty dictionary whenever more
than one matching declaration exists. Thus compatible partial documentation is
discarded along with genuinely conflicting metadata.

This is a context-adapter defect, not evidence that every SQL error comes from
the adapter, nor a measured product-level accuracy improvement.

## Opt-In Repair

`experiments/spider33/public_contract_fragments.py` combines declarations only
when they are compatible:

- Require an unambiguous existing column list that covers every partial list;
  retain that list's field order rather than inventing a new one.
- Preserve descriptions, public constraints and tests. Unequal descriptions,
  test configurations, field orders or model settings cause abstention.
- Keep source paths and file hashes in the resolution receipt. Scan only public
  project metadata, never scorer inputs, reference outputs or previous answers.
- Retain the original single-declaration behavior. No extra model calls and no
  SQL rewriting are added by the resolver.

The experimental generator scopes the override to a single `_write` action and
restores the original adapter afterwards. Existing evaluation workers and
product defaults are unchanged.

## Verification and Scope

The fixed62 offline scan found three duplicate model declarations, all in
`airbnb001`; all three are compatible fragments. This is one affected task,
not a general explanation for the remaining failures.

The resolver and actual Entry tests, together with existing module-context
tests, passed **29 tests**. The actual Entry test verifies that the old arm
rejects contract-first generation before any model call, whereas the repaired
arm receives the complete public contract and makes one mocked SQL-generation
call. Conflicting metadata still produces no merged contract.

Both full-flow offline preflights passed for a fresh matched diagnostic:
`runs/spider33_20261027/airbnb_contract_fragments_pair_r1`.
Each passed official scorer self-match, DBT parse and real Entry offline
execution, with zero model calls. Both arms retain identical product source,
public inputs, calculation/ordering context and generation settings. The only
new difference is compatible public-contract resolution.

The prepared diagnostic is limited to 20 actual requests per arm, 40 total,
zero grace and no automatic retries; stop new dispatch at observed account
movement of USD2, subject to in-flight overshoot. It must not overlap the live
infrastructure-recovery queue and must not be merged into the fixed62 score.
The live-run rejection guard and both runtime locks were checked successfully.
After the recovery closed, the prepared diagnostic launched its old-policy
control. That arm stopped on a provider CPU-overload HTTP503 after nine real
requests. The repaired arm was not launched, and no retry or expansion followed.
All nine starts have terminal receipts; one has unknown usage. Observed account
movement was USD0.072878, closing at USD148.478250. This failed pair cannot
establish whether compatible metadata improves task accuracy.

## Current Evaluation Evidence

At `2026-10-26T19:20:59+00:00`, the unchanged ordering-context scan plus its
declared infrastructure-only recovery has 49 valid outcomes, 18 correct and
13 pending/unscored tasks on the fixed62 set. On 42 common-valid tasks, both
the prior baseline and current version score 16. This does not establish a
whole-cohort improvement over the previous closed 18/62 result.

The recovery window's latest verified account observation at
`2026-10-26T19:20:31+00:00` is USD1.866966 movement since its USD151.827122
opening balance, leaving USD149.960156. These are account observations, not
an itemized invoice. Its checkpoint has 85 request starts and 85 terminal
receipts, including one error with unknown token usage; unknown is not zero
cost. Original scan and intervening negative diagnostic costs remain separate.

The closed BIRD-SQL comparison remains 16/31 common-valid questions for both
versions. Nothing in this offline repair changes those scores or proves the
Spider 33% target has been reached.

## Separate Target-Identity Diagnosis

A zero-model public-identity audit of 112 saved module inputs from 52 valid
jobs found 102 requests for originally declared models and ten requests for
new model identities across six tasks. This is not a verdict that all ten
requests are wrong: new intermediate helpers and public metadata repairs can
be legitimate. No blanket restriction on new models was added.

In the specific Lever regression, posthoc official comparison locates a missing
`lever__posting_enhanced` relation. The agent instead generated
`lever__posting_complete_report`. That new table also omits 18 fields from the
original public model contract, so simply renaming it would not establish a
correct answer. This is distinct from the compatible-fragment defect: Lever's
original requested model contract is available and unambiguous, but the agent
chose a new target identity.

The reusable audit reads public metadata and immutable module-request snapshots
only; it never uses gold to choose a target, changes predictions, or changes
any official score. Evidence:
`runs/spider33_20261027/module_target_bindings_audit_r1.json` and
`runs/spider33_20261026/ordering_wrong_diagnostics_r1/lever001.json`.
