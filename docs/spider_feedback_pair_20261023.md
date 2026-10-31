# Spider Full-Workflow Diagnostic Pair, 2026-10-23

## Design And Observed Results

After separate user approval for at most40 actual calls, one known-failing
task (`tickit002`) was run once per arm. Both used enhanced flags, input-aware
public context, the bounded optional-input catalog, candidates off, a shared
20-call project-plus-module limit, native8192 transport allowance and zero grace.
Both used the same current connector and independent fresh workspaces. Product
source differed only in `core/result_checks.py`. No retries or additional tasks.

| Measure | Old checker | New checker |
| --- | ---: | ---: |
| Official submitted / correct | 1 / 0 | 1 / 1 |
| Actual gateway calls | 15 | 15 |
| Project / SQL-module calls | 13 / 2 | 13 / 2 |
| Agent task elapsed time | 239.70 s | 260.46 s |
| Worker time including scoring | 287.13 s | 330.66 s |
| Provider input tokens | 205,033 | 203,575 |
| Provider output tokens | 4,010 | 7,286 |
| Provider cached-input tokens | 76,280 | 61,649 |
| Partial-NULL feedback events reaching model | 0 | 0 |

Total actual calls were30/40, all completed; no HTTP errors, unknown usage or
unfinished attempts. Observed account deduction was USD0.279820:USD0.128830
after the first arm and USD0.150990 for the following balance interval. These
are account-quota differences, not verified per-request token-price invoices.
Final balance snapshot:USD233.728748. No unused allowance is repurposed.

Official scoring used `official_eval_utils.duckdb_match_isolated`; both candidate
databases were scored separately, with no historical answer merge. This proves
that the current route can solve this task within20 calls, not a33% cohort score.

## What Explains The Difference?

The added partial-NULL feedback did NOT trigger in this pair, so this success
does not verify that feedback improves model behavior. Independent stochastic
project rollouts took different actions before any possible feedback:

- The old-checker run repaired the sales model YAML only after its SQL generation
  and first DBT attempt. Its actual listings Entry packet had no parsed required
  columns, although raw invalid public YAML remained visible. SQL generation
  used staging users, producing189,339 listings.
- The new-checker run repaired that YAML before listings generation. Its actual
  Entry packet had14 declared fields; generation used the curated seller input
  and produced177,417 listings. The optional seller input was available to BOTH
  arms, so this is not evidence that only the new arm could access it.

Both SQLs had matching INNER JOINs rather than a late feedback-driven LEFT-to-
INNER change. This suggests checking public-contract availability and workflow
ordering as another stability issue. It does not prove that field availability
alone caused source selection:the rollouts also made different plans.

Actual initial request JSON bodies differed in preflight DBT clock prefixes.
After normalizing ONLY those log-line clocks, the initial payloads match. No
source time value, user text, prompt policy or saved wire evidence was normalized
or modified during generation. One pair cannot establish a general causal effect.

## Evidence And Scope

Evidence root:`runs/spider33_20261022/feedback_pair_preflight_r1`.
`paid_execution/terminal_audit.json` verifies113 archived runtime files, the runner
snapshot and all30 actual outgoing JSON body snapshots against journal hashes,
model fields, token limits and character counts. Bodies exclude headers and redact
the known API key. Each attempt retains start/completion/usage/request identity.
Entry packets, agent actions, submitted databases and official scores are kept.

The user-approved experiment is complete and closed at30 calls. Full-cohort best
remains16/62 (25.8%); this new diagnostic success is not spliced into that score.
The>=21/62 (33%) objective remains unverified/unachieved. Do not promote the new
feedback as an accuracy gain, consume spare calls, retry this task, or launch a
cohort without a new user decision.
