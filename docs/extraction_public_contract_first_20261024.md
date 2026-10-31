# Contract-first prototype: feasibility, not an accuracy claim

The latest-source replay produced no gain (1/5 before and1/5 after). The fresh
fixed62 result remains17 confirmed correct; this prototype does not replace it.

## Implemented

`experiments/spider33/public_contract_first.py` discovers public model contracts
without running Jinja, DBT, SQL or a model. It preserves metadata hashes and
rejects ambiguous identities, unsafe paths, duplicate declarations, unresolved
control configuration, and unsupported multi-model ordering. A proposed SQL
location beside its declaration is a policy, not a recovered original filename.
Only public text metadata is inventoried; database/seed row contents and scorer
data do not participate in planning. Configured public model folders named
`gold` are not automatically confused with external evaluator files.

`ModuleDbtGenerator.generate_from_public_contract` is an explicit new model
generation entry. It calls the real ExtractionEntry with public requirements,
the ordinary source bridge and physical SQL rebinding. The caller's SQL proposal
is genuinely absent (JSON null), not a fabricated SELECT placeholder. Existing
`write_file` behavior remains proposal-guided by default.

The method requires an existing shared20-request state with remaining capacity
and never resets it. **The caller still must install the actual transport-level
HTTP budget**; a dictionary is not enforcement. This is not yet a full task
runner, automatic fallback, or paid launcher. It does not allocate another20
requests, guess a missing dependency order, or switch compiled/scoped input
plans without a caller SQL proposal. A frozen metadata plan must be revalidated
by the eventual executor before preparation or generation.

## Actual feasibility audit

`runs/spider33_20261024/public_contract_first_audit_r1.json` covers exactly the
pre-existing fixed62 and does not use scores for eligibility. Under the strict
current rules, **only movie_recomm001 is a direct-route candidate**. The other61
remain explicit fallbacks, notably dynamic project variables (23), multiple
missing models without explicit order (15), and legacy model paths (7).

This is not sufficient coverage to achieve33% by itself and is not promoted as
a general replacement. A useful next integration is per-model contract-first
generation inside an existing planner: preserve its target/dependency decisions
and shared budget, while avoiding the speculative SQL draft. Configuration
resolution should be expanded only with evidence, not by silently ignoring
unknown variables or declaring missing models independent.

## Verification and costs

The planner passed64 offline tests with one Windows link-privilege skip. Entry
integration tests use the real ExtractionEntry/native engine and source bridge
with model output stubbed. They verify no outer planning call, no SQL proposal,
required columns, preserved budget identity, physical source names, and rejection
before generation for occupied/disabled/unverified targets or exhausted budgets.

The initial prototype and feasibility audit used no real model calls. Passing
tests and fewer potential planning calls are not evidence of improved
correctness or lower measured runtime. Subsequent diagnostics below are
separate from the initial feasibility audit and the completed fresh validation.

## Closed four-request diagnostic

`runs/spider33_20261024/proposal_influence_r1/` preserves four real HTTP requests,
four terminal records, raw completions and account observations. Observed
account decrease was USD0.122174. No requests were retried and this diagnostic
is closed. All four HTTP responses were 200 with known usage; local parsing or
SQL failures do not erase their costs. The requested output cap was8192, but
one provider response reported8767 completion tokens. A request parameter is
not a hard provider billing guarantee.

The paired module inputs reuse the first captured actual generation requests
for Analytics Engineering and Netflix. Input hashes, actual source tables,
schemas, public contracts, upstream definitions and planning context were
verified. The only semantic field changed was `untrusted_sql_proposal` to null.
There was no full task rerun and no official accuracy measurement.

The initial diagnostic's strict JSON parser rejected two reasoning-prefixed
responses. Offline reanalysis applied the actual production parser and alias
normalizer uniformly to all four saved responses, without another model call
or SQL repair. This was a diagnostic parser mismatch, not a newly discovered
production bridge failure. Both original and reanalyzed reports are retained.

| Task | With caller draft | Without caller draft |
| --- | --- | --- |
| Analytics Engineering |58 rows;55 rows in5 duplicate customer-ID groups |14 rows;10 rows in4 duplicate groups |
| Netflix | SQL parse error |109 rows;24 null required timestamp values |

These public checks are advisory necessary conditions, not the official
matcher. Fewer rows or fewer duplicate groups are not correctness gains and
may reflect dropped population. No arm passed all observed checks. This small
result does not justify another large paid cohort or a33% claim.

## Opt-in per-model integration

`ModuleDbtGenerator.module_generation_mode='contract_first'` now lets the
existing planner keep choosing targets and execution order while delegating
SQL generation without a speculative outer draft. The default is still
`proposal`. The initial prototype was not wired into the CLI or a paid launcher;
the later complete-task diagnostic below adds an explicit trial-only CLI flag.
It requires project-actions, all public inputs, model-level plans, an explicit
unambiguous enabled column contract, and remaining shared20 HTTP capacity.

When a target lacks an eligible contract, the action returns a typed fallback
request without a model call. The planner may supply an explicit SQL proposal
under the same remaining budget. No declarations are invented, no allowance
is reset, and non-SQL file edits retain the existing route. As with the direct
entry, callers must install the real transport-level HTTP guard.

An optional bounded `dependency_refs` list supplies public upstream model names
instead of embedding a SQL draft. Its lookup seed is metadata only, never
executed SQL. The existing resolver retrieves actual upstream code; all raw
sources remain available. Self-references, duplicates and SQL-like strings
are rejected. Actual dependency choices still belong to the planner. This
full policy has not been live-tested and is not an isolated ablation of the
four-request diagnostic, which preserved the original upstream definitions.

The next live test must freeze this explicit policy and verify the shared
transport guard and complete task inputs first. No new large cohort is
authorized. The formal result remains17 confirmed correct out of fixed62,
with3 transport-unknown outcomes; the33% goal is not achieved.

Final focused regression:222 passed,1 skipped for Windows symlink privileges,
54.96 seconds. These tests made no real API calls.

## Later complete-task diagnostic

`docs/extraction_contract_pair_20261024.md` records the subsequent Netflix
diagnostic: the control stopped on its17th request's transport timeout, the
other arm was not dispatched, and observed cost was USD0.379120. It supplies
no paired accuracy evidence. A later opt-in fallback-interface guard addresses
one observed wrong-model output shape, without another paid call or default
promotion. Original runtime/results remain archived and unchanged.
