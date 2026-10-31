# Extraction: Paper Scope and Freeze Brief

Technical evidence and authoring notes, not manuscript-ready prose.
Prepared against the local extraction development worktree on 2026-10-25.
The supplied 2026-10-24 system outline is the intended integration design.
The latest shared repository/Overleaf could not be inspected through the current
connection, so local integration findings must not be attributed to latest main.

## 1. Ownership and Deadlines

| Deliverable | Owner scope | Deadline supplied by the team |
| --- | --- | --- |
| Section 4.2.1 Data Extraction | Module design, execution, outputs, local evidence and repair | 2026-10-29 |
| Extraction contribution to Section 5.2 | Reproducible module results, efficiency, cost and limitations | 2026-10-31 |
| Interfaces to Sections 4.3-4.5 | Coordinate with the shared harness, artifact and router authors | Before method freeze |

Do not duplicate the global Router, Stage Registry, V1-V3 or artifact-bus design
inside the extraction section. Describe what Extraction supplies to those layers.

## 2. Recommended Method to Freeze

The stable method is evidence-grounded, native-first extraction with conditional,
bounded repair. "Fast" denotes an execution path, not necessarily a smaller model.
Use the same explicitly configured model when reporting a same-model comparison.

```text
question + datasource specifications + optional output requirements/documentation
  -> source/schema preparation and bounded context
  -> structured sources: SQL generation -> deterministic execution/checks
  -> triggered repair using SQL, error and result evidence
  -> structured result + SQL + execution/usage history
  -> stage adapter -> file artifact and downstream consumption

image sources -> image-specific agent/tools -> structured table -> file adapter
```

Keep the existing image route distinct from SQL execution. Implementation of an
image path is not evidence of evaluated image-extraction accuracy.

Retain the format-adaptive/context and local alignment/role/grain options as an
explicit evaluated profile. Single-entity tie handling and descriptive-field
preferences are assumptions, not proofs of user intent; describe them accordingly.
Do not enable every experimental semantic reviewer, planner or candidate judge.

The public-worklist-first DBT strategy is a candidate project-level enhancement,
not a measured replacement for the stable SDK profile. It identifies missing
models using public metadata, delegates generation to the real ExtractionEntry,
then returns to verification/repair. Unsupported metadata uses the normal path
under the same remaining request budget. No separate20-call allowance is created.
Do not present it as a default production capability or a whole-cohort gain yet.

## 3. Suggested Structure for Section 4.2.1

1. **Scope and interface.** State supported source families, the natural-language
   request, optional required columns/context, and the structured result. Explain
   independent SDK use as well as stage invocation. Enumerate only tested source
   capabilities in an evaluation claim.
2. **Evidence-grounded execution.** Explain schema/context preparation, SQL
   generation and deterministic data execution. Avoid a chronological inventory
   of every heuristic explored during development.
3. **Conditional repair.** Explain trigger evidence, bounded tool/model work and
   preserved original requirements. Separate execution/shape failures from
   business-semantic uncertainty and transport failures.
4. **Artifact/evidence handoff.** Explain rows/columns/SQL, file publication and
   evidence needed by shared verification. State the limits of those checks.

Use one small module flow diagram, not another four-plane system overview.
Provide structured-source and image branches if both belong to the submitted
implementation. Do not claim optional checks are unconditional defaults.

## 4. Verification Boundaries

| Property | What can be supported | What must not be inferred |
| --- | --- | --- |
| SQL execution | A query executed and produced the recorded result | The business interpretation is correct |
| Required output columns | Named columns are present | Each name is bound to the intended business field |
| Explicit output contract | Declared not-null, uniqueness and minimum-row constraints can be checked on full results | An undeclared row universe or every semantic property is correct |
| Risk observations | Empty results, suspicious NULLs or other evidence can trigger investigation | Every empty result is wrong or every NULL is an error |
| Query/usage history | Attempted SQL, tool actions and available usage are inspectable | Every historical failed request has known tokens or a reconciled dollar bill |
| File serialization | Results can be consumed without copying all rows through a prompt | The new system-wide Typed Artifact Bus is fully integrated in this local branch |

The current output-contract implementation returns violated/unverified states
and does not repair data merely to pass a constraint. Full schema-consistent
rows are required; a preview is not a certificate. The current hybrid trigger
includes empty results; this is a repair heuristic and should be documented as
such, not advertised as an infallible semantic verifier.

V1 Publish Verifier, V2 Delivery Verifier and V3 Content Auditor are owned by the
shared system design. Extraction's local checks and optional semantic features
must not be renamed V1-V3 or counted as three implemented global gates.
In particular, V3 is not the module's conditional SQL-repair agent.

## 5. Verified Evidence Available Now

| Study | Result | Appropriate use and qualification |
| --- | --- | --- |
| HDRBench development60, frozen52 profile | 52/60 (86.7%); all 60 SQLs execute; mean 14.756 s; P50 7.868 s; P90 30.535 s; 63 requests | Repeatedly used development cohort, not held-out generalization |
| Preceding complete HDRBench baseline | 46/60 (76.7%); mean 13.484 s; 70 requests | Sequential comparison, not a randomized isolated ablation |
| Fresh Spider fixed62, provided-validationR2 | 17 confirmed correct/62 (27.4%); 59 valid outcomes; 3 transport-unknowns; observed account decrease USD16.084458 | Includes 9 no-model-baseline successes and 8 additional pipeline successes; do not label all 17 newly inferred SQL solutions |
| Greenhouse public-worklist diagnostic | 1 official success; 9 HTTP calls; 1366.859 s; observed account decrease USD0.264070 | One predeclared known-failure diagnostic, not a cohort accuracy or low-latency result |
| New authorized worklist fixed62 measurement | No paid model calls yet; 61 offline gates ready, Divvy reference self-test failed | No new correctness or cost result to place in a paper table |

HDRBench52 known tokens:149493 input,47426 output,17180 cached-input (a subset
of input). Baseline tokens:199913 input,39979 output,63921 cached-input. Input
and requests decreased but output increased; per-task mean latency increased
about9.4%. No verified dollar-cost comparison exists for these two HDRBench runs.
Do not claim a universal improvement in accuracy, latency and cost simultaneously.

Four local edits in the52 run have saved-SQL, zero-model counterfactual replay
evidence. They do not causally explain the whole sequential net gain of six.
Keep replay results distinct from fresh model runs and full pipeline ablations.

The original large-scale BIRD/Spider three-model/three-agent/three-run archives
must be re-indexed and checked before freezing the paper's main comparison
tables. This brief does not reconstruct or certify those older tables.
Do not attribute old-system benchmark numbers to a newer optimized runtime.

## 6. Integration Checks Before Claiming the Submitted System

The inspected local branch is `dev/extraction52-review-20261021`, HEAD
`1dcc2029305515aece2f5c1be233cb9df6f8bd82`, with uncommitted research changes.
HEAD alone therefore does not reproduce a trial. Keep its frozen sources,
explicit configuration and raw result/ledger together.

- Confirm the actual submitted stage adapter passes original question, semantic
  documentation/source restrictions and optional output constraints to Entry.
- Confirm the evaluated extraction profile is selected explicitly. In this local
  adapter, `ExtractionEntry(model_name=..., base_savedir=...)` does not explicitly
  enable all52-profile switches or pass semantic_context/output_contract.
- Confirm native and repair model identities/configuration when a same-model
  comparison is claimed; constructor defaults alone do not establish equality.
- Align artifact publication with the latest Typed Artifact Bus contract: artifact
  path/type, schema/preview, source/query references and scoped verification
  issues. The local adapter currently publishes CSV/XLSX and run context.
- Do not turn Entry success or an unverified/not-applicable check into an
  unconditional VERIFIED verdict. Preserve the checked properties and uncertainty
  when mapping local results into the system's publication status.
- Keep source values and credentials out of public provenance/usage exports.
- Separate model/agent failures, infrastructure failures and unknown billing;
  never drop failed tasks silently or call unknown tokens zero consumption.

These are local integration findings, not proof that latest main lacks a feature.
Coordinate with the shared-system owner before changing the global stage contract.

## 7. Minimal Remaining Work for the Paper

1. Freeze the module interface, evaluated profile and evidence handoff with the
   system integrator. Complete methods and diagram materials without waiting
   for a33% result.
2. Decouple admission of scoreable tasks from Divvy's expensive local reference
   self-test. Preserve the fixed62 denominator and explicitly report unscored
   tasks; do not alter the official comparator or the20-call model budget.
3. Complete the already authorized measurement, with the observedUSD20 dispatch
   stop and all-attempt accounting. There is no permission for an unbounded new
   cohort, repeated paid retries or answer unions.
4. Prefer a small number of hypothesis-specific, budgeted ablations over another
   architecture search. Report quality together with latency, requests/tokens,
   repair frequency, deliverability and failure categories.
5. Supply one traceable successful repair and one case where structural checks
   pass but semantic correctness fails. State exactly what is and is not verified.

The33% target remains active and unverified. A method section can be finalized
before that result; a result claim cannot.

## 8. Source and Result Index

- `src/tableflow/extraction/extraction_entry.py`: public configuration/extract interface.
- `src/tableflow/extraction/agents/hybrid_sql_agent.py`: conditional repair, image branch and hybrid metrics.
- `src/tableflow/extraction/agents/openai_sql_agent.py`: SQL/result/history payload.
- `src/tableflow/extraction/core/native_engine.py`: source loading and execution paths.
- `src/tableflow/extraction/core/output_contract.py`: scope and limits of explicit output checks.
- `src/tableflow/system/stages.py`: stage invocation and CSV/XLSX serialization.
- `src/tableflow/system/stage_tools.py`: MCP stage wrapper, compact result and run-scoped context.
- `runs/extraction_goal52_20261019/relational_grain60/{run_config,comparison}.json`.
- `runs/extraction_goal52_20261019/relational_grain_src`: measured product snapshot.
- `runs/spider33_20261024/provided_validation_r2/fresh_report.json`.
- `runs/spider33_20261025/greenhouse_worklist_first_one_r1/paid_execution/report.json`.
- `runs/spider33_20261025/worklist_validation_r2/offline/progress.json`.
- `docs/extraction_goal52_results_20261020.md` and `docs/extraction_worklist_fresh_probe_20261025.md`.
