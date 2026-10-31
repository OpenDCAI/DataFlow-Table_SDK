# Extraction Manuscript Draft

Author review draft, 2026-10-28. Scope: Section 4.2.1 and Extraction's contribution to Section 5.2. This is not a claim that the latest shared main branch has been integrated or evaluated. The prose below describes the inspected local implementation; the author checklist is outside the proposed manuscript text.

## 4.2.1 Data Extraction

### Interface and execution

The Extraction module turns a natural-language request over specified data sources into a table and its execution evidence. Its public interface accepts source specifications, the original question, and optional required columns, semantic documentation, and output constraints. The module can be invoked independently through the SDK or through a workflow-stage adapter. Structured sources, including CSV, SQLite, and Parquet, use SQL-based execution; image inputs follow a separate vision-tool path rather than being treated as SQL relations.

For structured sources, TableFlow separates model-generated query logic from deterministic data execution. The runtime prepares schema information and bounded evidence such as sample values and candidate relationships. The model generates SQL, while the execution engine accesses the specified sources and materializes the result. Compact result previews support subsequent reasoning without requiring the full result to pass through the model context. The runtime retains the query and result history so that later inspection can connect an output to the computation that produced it.

The hybrid execution path first attempts direct SQL generation. It escalates to a tool-enabled repair agent only when the first attempt is rejected, for example because execution fails, required columns are missing, or the result is empty. Empty-result escalation is a recovery heuristic: an empty result can be correct. The repair context retains the original request, attempted SQL, and available execution or result evidence. Repair attempts are bounded by configuration rather than continued until a desired answer appears. A fast path here denotes less orchestration, not necessarily a smaller model; same-model experiments configure generation and repair explicitly.

### Evidence and validation

Validation is property-specific rather than an unconditional assertion of semantic correctness. Read-only SQL checks constrain executable queries. Required-column checks establish output presence, not correct business-field interpretation. Optional caller-declared output contracts check properties such as non-null columns, compound-key uniqueness, and a minimum row count against the complete result. Their reports distinguish violations from properties that could not be verified. A short preview cannot establish a full-result constraint.

Semantic documentation provides additional evidence for source and measure selection. Bounded context utilities can expose caller-supplied relation descriptions and upstream definitions, retaining their provenance. Such evidence guides generation but does not establish an authoritative business interpretation. Likewise, diagnostic observations do not justify silently deduplicating results, filling missing values, or weakening a caller's constraints. When additional repair is requested by a surrounding workflow, its calls must remain within that workflow's existing budget.

### Artifact handoff

The module returns structured rows and columns together with query history, available validation reports, and usage information. The stage adapter serializes successful table results as file artifacts for downstream consumption; structured image-table outputs have a separate serialization path. Subsequent stages can consume these files rather than reconstructing a table from conversational text. Extraction supplies local evidence to the system-wide verification architecture; its SQL-repair loop is not the shared content auditor, and successful execution alone does not certify business correctness.

## 5.2 Extraction Evaluation: Draft Material

### Module development study

On the fixed 60-task HDRBench development cohort, the explicitly configured extraction profile achieved 52/60 correct answers, compared with 46/60 in the preceding complete run. All 60 final queries executed. Mean final-attempt latency increased from 13.48 to 14.76 seconds, while request count decreased from 70 to 63. Reported input tokens decreased from 199,913 to 149,493, but output tokens increased from 39,979 to 47,426. This cohort was repeatedly used during development, and the sequential comparison is not a randomized ablation or held-out generalization result.

### Project-level validation

The closed Spider2-DBT module-assisted validation confirmed 20 correct outcomes on a fixed 62-task cohort (32.3%). There were 53 valid outcomes, including 50 submitted candidates, and nine infrastructure-unscored tasks. Of the 20 successes, 12 involved model-driven SQL workflows, six reused the original provided database, and two completed results using provided relations. These mechanisms are reported separately rather than attributing all successes to newly inferred SQL. On 46 tasks with valid outcomes in both this version and the prior closed baseline, the counts were 18 and 17 correct, respectively; this difference does not establish a general improvement.

The full BIRD-Interact old/new comparison remains in progress and is excluded from final result claims. Its final table must use the frozen 300-task manifest and retain valid wrong outcomes as well as correct ones.

## Author Checklist (Not Manuscript Text)

- Confirm the submitted system adapter forwards semantic documentation and explicit output contracts. The inspected `run_extraction_stage` currently forwards the question, source specifications, and required columns, but not these optional arguments.
- Confirm the evaluated profile is explicitly enabled in the integrated system. The 52/60 profile is opt-in, not the constructor default.
- Verify the model identity for every route. The native-generation fallback and SDK model can differ if only one constructor argument is set.
- Keep three execution settings distinct: hybrid SDK extraction, BIRD's interactive SQL agent, and Spider's project-level module-assisted harness. Their results do not measure an identical execution path.
- Keep the shared V1-V3 verifiers and Router design in their owners' sections; do not present local module checks as those global components.
- Reconcile the original two-benchmark, three-model, three-agent, three-run archives before placing their tables in the final paper. Do not attribute historical scores to the newly optimized profile.
- Replace the BIRD pending statement only after the fixed300 run and first-valid aggregation close. Disclose the common scorer compatibility correction in reproducibility material.
- No external related-work or state-of-the-art claims are made here. Add citations only after checking the original sources and aligning with the paper's Related Work section.

## Local Evidence Index

| Claim | Inspected source or evidence |
| --- | --- |
| Public interface and optional profile settings | `src/tableflow/extraction/extraction_entry.py` |
| Direct generation and conditional repair | `src/tableflow/extraction/agents/hybrid_sql_agent.py` |
| Structured execution | `src/tableflow/extraction/core/native_engine.py` |
| Explicit contract semantics | `src/tableflow/extraction/core/output_contract.py`; `docs/extraction_output_contract.md` |
| Bounded upstream-definition context | `src/tableflow/extraction/core/context_retrieval.py`; `docs/extraction_input_context.md` |
| Stage invocation and serialization | `src/tableflow/system/stages.py` |
| 52/60 development result, limitations and tokens | `docs/extraction_goal52_results_20261020.md`; `runs/extraction_goal52_20261019/relational_grain60` |
| Spider closed result and mechanism breakdown | `runs/spider33_20261027/ordering_fixed62_infra_once_r1/combined_report.json`; `docs/extraction_ordering_closed_results_20261027.md` |
| BIRD scoring correction and maintenance | `docs/extraction_bird_oracle_selfcheck_20261028.md` |
