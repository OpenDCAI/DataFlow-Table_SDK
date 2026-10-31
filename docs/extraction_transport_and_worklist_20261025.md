# Longer-request diagnostic and public-worklist-first prototype

## Fresh one-task evidence

The previous continuation made progress on synchronous failure protection, but
did not produce a SQL candidate. This experiment changes only request protection
within the current contract-first/public-interface route: project and native
request timeouts600seconds instead of180. Shared20 actual HTTP calls, native8192,
zero grace/retry,1800-second infrastructure watchdog, unchanged input data and
official single-thread scorer remain. USD1 observed stop/USD50 reserve are not
hard provider billing caps. Preparation and the actual Entry task-loop smoke
passed before credentials were loaded. The thin diagnostic wrapper is included
in the frozen runtime archive.

The fixed Asana001 candidate completed in840.875seconds with20 starts/20 terminal
HTTP200 responses, all usage known, no retry and no unfinished attempt. Both
requested and returned model fields are `claude-sonnet-5`; returned fields alone
do not independently audit provider routing. Both intended SQL models were
generated and materialized, and the agent itself called finish. No grace or
post-budget model request was used. Official score:0, one submitted candidate.

One valid outer-planner response took210.927seconds, showing that the old180s
request guard can truncate a response that would eventually complete. It does
not prove all previous timeouts had that cause, nor that600s is a benchmark
requirement. This remains a diagnostic configuration, not a silent formal default.

### What consumed the time

The two native SQL requests took38.198seconds total, with70206 input/1864 output
tokens. All20 HTTP intervals total797.657seconds; other18 outer-planner requests
therefore consumed759.460seconds. The full job was840.875seconds. These are
observed times for this closed task, not a prediction for another run, and do
not distinguish model computation, network time or gateway queueing.

The agent built the two targets successfully, then tried rebuilding existing
intermediates before their ancestors existed, then ran the complete public
project successfully, then repeated an identical selected command which the
harness refused. Much of the expensive planner activity did not rewrite the two
generated SQLs. It is not accurate to describe all14 minutes as SQL generation.

### What was actually wrong

Posthoc isolated aggregate diagnostics, never generation inputs:

- User report:20 rows, passed the official checked columns.
- Team report:25 rows, only checked `active_projects` failed.
- Exactly2 of25 collection strings differ; all25 comma-token multisets match.
- Public project names contain no comma or surrounding whitespace, and every
  split token occurs in those original public names, so the delimiter diagnostic
  is unambiguous for these inputs. Source/candidate/reference hashes are unchanged.

This is a collection-string ordering sensitivity, not missing output or evidence
that every team metric is wrong. The public string-aggregation macro has no
declared ORDER BY. No alphabetical sort, answer rewrite, scorer change or
posthoc success selection is introduced to match the reference. Official0 stays0.
Passing checked user columns does not certify unscored columns or every join's
business semantics. The supplemental collection comparison is not a replacement
for the official task metric and is not added to formal correctness.

## Architecture prototype, offline only

Rather than asking a model to rediscover missing outputs repeatedly, the new
experimental worklist reads the configured public DBT model roots and literal
metadata. It lists ALL missing models only when the complete set has1-4 models
with unambiguous identities/column contracts. It never chooses a favorable subset
or reads source rows, score labels or reference SQL. Disabled models, root/path
escapes, unresolved configuration, duplicate interfaces and malformed metadata
remain explicit abstentions. Harness passthroughs are not business implementations.

An input-lock-verified fixed62 audit found48 candidate worklists and14
abstentions. This is metadata feasibility, not48 executable or correct tasks.
Dependency order is explicitly unverified; lexical order is only a bootstrap
heuristic, not inferred business lineage.

`WorklistFirstGenerator` is an experimental subclass, not a changed product or
formal default. For a supported public worklist it routes targets directly to
the existing actual ExtractionEntry, attempts selected DBT materialization, then
hands the full tool feedback to the ordinary planner for verification/repair.
The caller does not supply a SQL draft. A failed/unverified bootstrap tool hands
control back immediately, without static retry or budget reset. Unsupported
metadata follows the normal planner route. The original no-model provided-input
baseline remains inside the inherited run path and is not relabelled SQL reasoning.

Deterministic orchestration actions do not consume model steps. The prototype
gives the action-loop guard room for those actions while preserving the SAME
shared20 HTTP boundary, no post-limit model calls and zero grace. A regression
simulates2 native calls plus18 planner calls and verifies that no hidden loop
limit prevents the20th call; original loop settings are restored afterwards.
This is not an additional25-model-request allowance.

Actual-loop offline tests exercise real Entry writes, then one stubbed planner
verification; two generated outputs and one planner call are observed. They do
not prove three calls suffice with real models. Tests also cover immediate
failure handoff, no budget reset, complete-set abstention and custom model roots.
The last combined regression passed81 tests in16.53seconds, with no API use.
No live worklist-first evaluation or cohort expansion has been dispatched.

## Accounting and conclusion

Fresh diagnostic known input444291/output19217/cached44881, observed account
movement USD0.382024 (USD192.887990->USD192.505966), all20 usages known. No new
quota/invalid-token error and no paid process remains active.

Cumulative3303 starts/3303 terminal, zero unfinished,13 historical HTTP errors/
unknown usages, known input68879581/output2706004/cached12554149. Historical
observed USD63.729902 spans multiple days; it is not this experiment's spend or
a per-request reconciled invoice. No additional paid calls followed this task.

Formal fresh validation remains17 confirmed correct over fixed62. The new task
was submitted but officially incorrect; it is not spliced into the cohort.
The >=33% goal remains unverified. Next validation should test the bootstrap on
a genuine missing-output failure, not chase a reference-specific string order.

## Evidence

- `runs/spider33_20261025/asana_transport600_one_r1/paid_execution/report.json`
- `runs/spider33_20261025/asana_transport600_one_r1/posthoc_aggregate_diagnostic.json`
- `runs/spider33_20261025/asana_transport600_one_r1/collection_order_diagnostic.json`
- `runs/spider33_20261025/public_worklist_feasibility_r1.json`
- `experiments/spider33/run_asana_transport_probe.py`
- `experiments/spider33/public_model_worklist.py`
- `experiments/spider33/worklist_first_generator.py`
- `experiments/spider33/test_worklist_first_generator.py`
