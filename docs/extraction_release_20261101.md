# Extraction stable implementation and evidence freeze

## Release scope

This review branch preserves the current product, explicit stable profile,
benchmark adapters, regression tests and data-free evaluation evidence. It does
not switch application defaults or claim integration into the upstream main
branch. It contains no datasets, databases, privileged simulator inputs, model
request/response bodies, credentials, or virtual environments.

The stable profile is `hybrid`, `format_adaptive`, column alignment,
relationship-role bridge, singular-grain/tie policy, descriptive binding and
`repair_policy_mode=legacy`, with `repair_mode=evidence_v2`. These last two
settings are different: evidence_v2 selects the tool-enabled repair runtime;
legacy selects its measured conservative policy, not the old no-tool runtime.
Use `examples/extraction_stable_profile.py` for an explicit SDK constructor.
The SDK repair provider must also be configured; the fast-path URL alone does
not configure Claude Agent SDK. The full reproducible environment requirements
remain in the existing development setup and lock files.

The source in `src/tableflow/{core,extraction}` matches every Python file in
the frozen Oct 30/31 formal-run snapshot after newline normalization. Additional
experimental capabilities remain available but opt-in. In particular,
`adaptive_evidence` is not enabled in the formal results and has not established
a reliable further improvement. This is a selected stable configuration, not a
claim that every later feature is better or that its constructor is the default.

## Evidence and its limits

| Study | Fixed set | Valid | Submitted | Officially correct |
| --- | ---: | ---: | ---: | ---: |
| Latest Spider2-DBT, Claude/Our | 67 | 61 | 56 | 18/67 (26.9%) |
| Latest BIRD-Interact, Claude/Our, incomplete | 300 | 28 | Not analogous | P1 7/28; P2 5/28; reward sum 6.4 |

Spider has 11 correct modeled-SQL outcomes and 7 correct allowed input/relation
reuse outcomes. Four reference-resource blocks, one scorer issue and one
transport/accounting-invalid ATP outcome remain unscored. Correct and incorrect
valid outcomes were preserved across continuation; no best-of answer union was
used. BIRD was not resumed by the Spider-only continuation and is not a completed
300-task result. Its partial percentages cannot be presented as final accuracy.

These results use the same product source but different adapters: Spider uses
the project harness and public ExtractionEntry; BIRD-Interact uses the product's
InteractiveSQLAgent with official tools, simulator and scorer. The latter is
not a measurement of the identical Entry repair path. Both cap agent model
requests at 20; official simulator requests are separate and recorded. The
1800-second infrastructure watchdog is not a 300-second solving cutoff.

The existing 52/60 lightweight development run remains the strongest complete
development-set score, not held-out generalization. The previous Spider 20/62
ordering-context run remains a distinct single run with 8 reuse/completion
successes; it is not overwritten by 18/67, nor directly comparable without a
fixed common-valid cohort. No new three-run or all-metric superiority is claimed.

Latest shared account snapshot: observed debit USD39.79342, available USD82.044186,
as of 2026-10-31 00:44 HKT. This includes earlier setup/failed segments and both
benchmarks, not a pure Spider bill. The Spider-only continuation added about
USD4.746072 through that snapshot. Unknown token usage and unmatched old request
starts are retained, not counted as free. No new model calls were made to
prepare this release.

Release verification: the extraction test suite completed with 1746 passed,
1 skipped and 4 passed subtests; the three new allowlisted-export/profile tests
also passed separately. These are offline tests, not fresh model accuracy
experiments, and do not certify other TableFlow modules. The branch additionally
records source and evidence hashes; generated LaTeX PDFs/build files are omitted.

Data-free evidence is in `docs/evidence/extraction_release_20261101/`:
`summary.json`, `task_outcomes.json` and an allowlisted `request_ledger.jsonl`.
The ledger covers starts and terminal receipts, including failures, but deliberately
omits prompts, bodies and raw data. Source and runtime hashes link the evidence
to the frozen implementation. Raw evidence remains local; this compact export
does not replace a complete private reproduction environment.

## Paper section review

The current Data Extraction subsection is mostly conservative and remains
consistent with the stable profile. No architecture rewrite is needed. The
following clarifications are advisable before the final manuscript:

1. **Make the conditional agent loop explicit.** One extraction task uses a fast
   SQL generation/execution attempt and, when rejected, a repair controller. It
   is not a fixed multi-agent debate or an always-running autonomous loop.
   The repair controller can return a validated local correction, or enter the
   SDK model/tool-observation/SQL-resubmission loop. Tool availability depends on
   failure classification and remaining budget; the stable policy may precompute
   evidence and restrict the remaining tools to submission. Do not claim all
   tools are freely available for every error.
2. **Name the opt-in local rules.** The evaluated profile includes column-label
   hypotheses, corroborated relationship-role handling and explicit grain/tie
   and descriptive-binding conventions. Therefore, SQL is model-generated but
   need not remain byte-for-byte unchanged until execution. These rules are
   not a semantic correctness certificate. The paper should disclose them,
   not present all gains as emergent agent reasoning.
3. **Preserve the contract distinction.** In the stable legacy policy, the SDK's
   explicit output-contract check runs at the end and does not automatically
   start another repair. The experimental adaptive policy can use supported
   public constraints during repair. Do not attribute that optional mechanism
   or its tiny ablations to the formal stable-profile scores.
4. **Keep module and harness boundaries.** Twenty model requests is an external
   evaluation cap, not the production default. Spider project exploration,
   public DBT worklists and provided-input reuse are adapter-level mechanisms;
   BIRD uses a separate interactive agent. Neither should be described as the
   module's universal SDK path. V1-V3 remain system-wide boundaries, not names
   for these local checks.
5. **Update evaluation, not historical claims.** Add 18/67 with its 61 valid
   outcomes and mechanism split; leave BIRD marked incomplete. Do not replace
   old three-model/three-agent/three-run tables with these Our-only single-run
   numbers or describe the 7 reuse successes as newly inferred SQL answers.

Suggested replacement for the conditional-repair explanation:

> The hybrid path first generates and executes a query. On rejection, a bounded
> repair controller uses the request, attempted query, and execution evidence to
> attempt a local correction or enter an LLM tool-use loop. The available
> diagnostic and submission tools depend on the observed failure and remaining
> budget. The controller validates submitted queries and returns an accepted
> result or an explicit failure. Thus, exploration is conditional and bounded,
> rather than an unconditional fixed sequence or unrestricted tool access.

Suggested addition to evidence-grounded execution:

> In the evaluated configuration, optional local rules also provide column-label
> hypotheses, corroborated relationship-role corrections, and explicit grain
> and descriptive-binding conventions. These are inspectable heuristics, not
> proofs of business-semantic correctness.

The existing `.tex` has not been changed by this release preparation; the
paragraphs above are proposed wording for author review. Image support is an
implemented route, not an accuracy claim validated by these structured benchmarks.
