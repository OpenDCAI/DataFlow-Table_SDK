# Spider2-DBT Extraction Module Generalization Evaluation

## Current Acceptance State

The offline readiness audit covers all 67 source-available tasks and both
frozen product versions. Both real entries and official gold self-matches
are verified on 63 task pairs (126 task/profile checks); chinook001,
airbnb002, biketheft001 and google_ads001 remain blocked by gold resources.
The focused compatibility suite has 77 passing tests, with its JUnit evidence
saved under the evaluation root. These are environment/component readiness
checks, not submissions, correct answers, or evidence of improved accuracy.

The final Divvy001 check preserves the project's duplicate public source
declarations. The common preflight classifies this observed, file-backed
metadata defect as agent task work; it neither repairs the YAML nor fabricates
SQL. Both frozen entries and the official matcher pass its offline execution
gate under the common policy. Product snapshots remain unchanged.

Formal model comparison is still incomplete. A single minimal gateway recheck
at 10:34 Hong Kong time on October 21 returned HTTP 403,
`insufficient_user_quota`, with provider-reported remaining balance
CNY -0.003971. It is fully journaled; it did not start a benchmark run. There
is no automatic paid retry while this external quota blocker persists.

`runs/spider_generalization_20261020/readiness_summary_20261021.json` and its
Markdown companion provide the audited status, source provenance, limitations,
last quota check and complete accounting. Older offline evidence remains
auditable, but every future paid trial must generate a fresh proof matching
the current harness; no stale proof or prior successful answer bypasses that
gate. No generalization conclusion has yet been established.

## Question and Comparison

Does the frozen 52/60 HDRBench development version transfer to Spider2-DBT,
relative to the frozen preceding 46/60 version? HDRBench was repeatedly used
for development and is not held-out evidence. Spider was evaluated earlier
in this project, but those historical results do not measure these two
module implementations under this adapter.

The historical `OurDbtGenerator` edits DBT projects directly; it does not call
the public `ExtractionEntry`. Reusing that agent unchanged would not test
the new module. The new paired experiment uses one common project agent,
but intercepts every SQL file write and requires the selected frozen public
`ExtractionEntry` to generate and execute the actual SQL. A proposed edit
that fails module execution is not silently written as a fallback.

| Component | Control | Enhanced |
| --- | --- | --- |
| Product snapshot | `runs/extraction_goal52_20261019/baseline46_src` | `runs/extraction_goal52_20261019/relational_grain_src` |
| Python source files | 33 | 39 |
| Requested model | claude-sonnet-5 | claude-sonnet-5 |
| Core path | Public ExtractionEntry, hybrid/evidence_v2 | Same |
| Context | format_adaptive | format_adaptive |
| Additional opt-in mechanisms | Absent in the older API | Column alignment, role bridge, singular grain, descriptive binding |
| Model budget | 20 actual upstream HTTP requests shared by project and module | Same |
| Native SQL generation output allowance | 8,192 tokens, explicitly adapted at the common transport boundary | Same |
| Native SQL request timeout | 180 seconds | Same |
| Official scorer connection threads / CPU watchdog | 1 / 600 seconds | Same |
| Completion grace / paid retry | 0 / 0 | Same |

This evaluates the complete frozen version difference, not an isolated causal
ablation of a single feature. Existing public SQL definitions, used variables,
source mappings and referenced macros are supplied identically as explicit
semantic documentation. Several local heuristics deliberately defer when this
documentation is present. Module logs retain semantic review histories so a
result is not attributed to a rule that never fired.

## Public Resources and Isolation

- Official upstream: https://github.com/xlang-ai/Spider2, revision
  `cafb867313aab4e674652054198f383cf4018943`.
- Public 68-task instruction manifest matches the earlier local manifest
  exactly, SHA256 `a001494767823be3d5b7bef7e4b31780a4beb4cec139050bd085a88f9772daa6`.
- Same 67 source-available tasks as the previous local evaluation;
  `gitcoin001` lacks its starting database. This omission is not a model error.
- Official source/gold archives were restored locally without invoking the
  upstream setup script that recursively deletes databases.
- Gold resource inventory now has 63 schema-compatible tasks. Three official
  filename mismatches were repaired using byte-identical databases from the
  same task directories, with hashes retained. No gold SQL or values were
  invented. Four source-available tasks remain resource-blocked: chinook001
  has a source-like gold database missing required output tables; airbnb002,
  biketheft001 and google_ads001 lack their gold databases. A freshly fetched
  official gold archive is identical to the surviving archive.
- The upstream project's [issue #101](https://github.com/xlang-ai/Spider2/issues/101)
  independently reports the missing airbnb002/biketheft001/google_ads001 gold
  resources and the gitcoin001 manifest/archive mismatch. Its closed status
  does not provide a public replacement resource. Chinook's additional
  missing output tables are established by our local archive/schema audit.
- Resource inventory is not the paid readiness gate. Each task/profile must
  separately prove real public-entry execution, correct frozen imports,
  DBT readiness and official gold self-match before any model dispatch.
- Scorer/gold metadata is read only in preflight/scoring, never added to
  agent prompts. Public project content and starting databases are the
  permitted inputs, including fixtures already shipped in those projects.

Current product APIs do not accept a native DuckDB datasource. The common
adapter exports full project relations and public data files to Parquet,
verifies bidirectional `EXCEPT ALL` equivalence, and maps successful module
SQL back to physical DBT relations/file readers. It does not trim the actual
source rows or invent joins. This bridge is evaluation-specific environment
adaptation, not a claimed product capability improvement.

Existing raw database tables referenced by public `ref()` calls but missing
DBT nodes get ephemeral `SELECT *` bindings when the relation is unique.
Those bindings do not compute target answers. Both versions receive the same
bounded public file previews and raw schema information to avoid spending
most of the shared budget on one-file-at-a-time discovery.

## Pilot Evidence and Launch Gates

The first activity001 pilot did invoke both real frozen modules, but was not
sufficient for expansion: both variants spent most requests discovering files
and neither produced a DBT candidate. Existing physical source relations were
not represented as DBT ref nodes, so project compilation also failed.

| Initial pilot | Requests | Module calls attempted | Submitted | Correct | Input tokens | Output tokens |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Control | 20 | 2 | 0 | 0 | 54,560 | 7,772 |
| Enhanced | 20 | 2 | 0 | 0 | 73,920 | 23,296 |

These are adaptation pilot results, not a generalization conclusion. They
remain in the accounting ledger and are not merged with subsequent attempts.
After common adapter fixes, both activity001 offline preflights parse the
project successfully and verify the official gold against itself. The second
paired pilot completed with one scored candidate from each version: control
was correct and enhanced was incorrect. That pilot used 19 and 20 requests,
respectively, and is retained separately rather than selecting its successes
for the formal run. Expansion requires observed real module use,
persisted SQL artifacts, successful candidate handoff and working official
scoring; this does not require that a candidate score as correct.

The subsequent fixed formal adapter protects harness-owned raw bindings and
compacts repeated public context. The complete 67-task/two-version queue has
started with two isolated workers. Its first enhanced playbook001 candidate
reached the actual frozen module and passed the official scorer in six HTTP
requests. This proves the delivery chain for that case, not aggregate gain.

Further inspection of provider001 found three native generation responses
ending with `finish_reason=length` at the product's lightweight 1,200-token
default. The third did not contain a usable complete SQL and entered bounded
repair. The initial formal dispatcher was stopped before broad expansion;
already paid workers were allowed to finish under their original budgets.
That run and its frozen harness ZIP remain as pre-compatibility evidence and
expenditure, not part of a cherry-picked success union.

The corrected run uniformly allows 8,192 native generation output tokens for
both versions, retains the shared 20-request cap, and records every transport
override before dispatch. The older frozen API cannot configure its native
hardcoded default directly, hence the identical policy at the common HTTP
boundary. Neither product snapshot is edited. This tests transfer under a
DBT-compatible output allowance, not the default 1,200-token deployment.
The 180-second native request timeout is operational protection, not a
300-second task cutoff; no extra task grace or model calls are granted.

asana001 is run first as the current diagnostic pair. The queue does not expand
unless both real modules are reached and at least one candidate is handed
off successfully. A correct score is not required to pass this adaptation
gate; negative results are retained rather than retuned until positive.

The first output-policy preflight hit the offline gold-self-match CPU limit
of 45 seconds while the earlier paid workers were still active. It dispatched
zero model requests. Gold self-check and candidate scoring protection are now
uniformly 180 seconds, with the same unmodified official matcher and a separate
offline preflight watchdog. This allowance does not increase model steps.
The earlier in-flight workers have all finished: pre-compatibility totals are
79 requests, 1,385,283 input tokens, 96,580 output tokens, 76,151 cached-input
tokens and zero unknown-usage requests. Including the preceding adaptation
pilots gives 158 requests, 2,652,302 input, 153,621 output and 121,968 cached
input; these totals are retained rather than charged only to successful jobs.

The corrected diagnostic pair has now reached both real frozen modules.
Its first native generation responses transmitted an 8,192-token allowance
and completed with `finish_reason=stop`: control produced 2,771 output tokens
and enhanced 2,244. Both SQLs executed successfully and returned 554 rows.
This confirms the configuration is effective beyond the former 1,200-token
cutoff; it is not a completed project score or a generalization finding.

The corrected control provider001 attempt subsequently delivered a candidate
in 14 requests but scored zero without a scorer error or generation-length
termination. Its provider key set exactly matches the gold's 85,196 NPIs,
but it produces 95,255 rows: 10,059 excess rows relative to one per NPI.
Its specialty mapping has 554 rows versus 874 in the gold; exact key-set
comparison finds 450 missing gold keys and 37 extra distinct keys (including
null). These are observed population/grain failures, not an infrastructure
excuse. This diagnosis is offline only and is not fed back into the running
enhanced attempt. Frozen product code remains unchanged throughout the run.

The output-allowance diagnostic also exposed a separate input adaptation
problem: the module could see physical relations but not the public logical
definitions needed to understand the proposed edit. The common adapter now
follows referenced public models, macros, variables and source mappings within
fixed file/content bounds. It does not read scorer/gold files or invent missing
definitions. Natural-language intent remains in `question`; source definitions
and the untrusted SQL proposal go into `semantic_context`. This separation
prevents incidental ORDER BY clauses in reference code from becoming user
requirements. Both frozen versions receive the same documentation policy.

Both Asana offline preflights verify 44 dependency-content fingerprints reaching
the actual module prompt, successful real public-entry execution, lossless
source export, DBT parsing and gold self-match, with zero model requests.
The combined DBT harness, adapter, context and accounting compatibility suite
reports 77 passed. No product snapshot was modified for Spider. Prior paid
attempts used different inputs and remain diagnostic evidence/accounting only;
their successful answers are not reused in the current paired result.

Full-cohort offline checking exposed unquoted Jinja scalars in public YAML.
Metadata reading now preserves such expressions as literal strings, without
rendering templates, resolving environment variables or modifying original
files. Invalid YAML not covered by this narrow literalization still raises at
the reader boundary. Dependency collection records its error, original public
text and hash within the existing content/file budget rather than silently
discarding it; invalid metadata is never claimed as a parsed field contract.
A no-network scan inspected 935 public YAML files and identified six additional
malformed files across google_play002, social_media001 and tickit002. The same
reader is used for both dependency discovery and model contracts. DBT's own
parse may continue to flag the original public file; when
the DuckDB adapter loaded and the error identifies a unique existing public
project or vendored dependency YAML file, this is reported as task work rather than missing runtime
infrastructure. Both agents receive that public parse diagnostic under the
unchanged shared request budget. Flicks passed real-entry execution and gold
self-match for both frozen versions after this fix; its metadata defect remains
for the agent to resolve, not for the harness to repair silently.
Both google_play002 frozen entries also execute successfully offline and pass
gold self-match; 19 dependency-content fingerprints reach each actual prompt.
Its dependency packet reaches the common content bound and explicitly reports
truncation. These probes verify adaptation, not answer correctness.

The offline cohort also found missing installed dependencies. Netflix001 and
scd001 passed both frozen-entry checks after installing their declared
dbt_utils versions (1.0.0 and 0.8.0). Retail001, zuora001 and
shopify_holistic_reporting001 also had their dependencies installed according
to the original exact versions or declared ranges; resolved versions are
retained in the public package-lock files. No requirement was upgraded to
follow an installer's latest-version recommendation.

Salesforce001 exposed a public CSV decoding failure. The common bridge now
explicitly reports an unreadable CSV's path, hash and error while retaining
all successfully exported sources with their full row-multiset checks. It
does not skip bad rows, guess an encoding, alter the original file, or claim
the unavailable file has been read. The same source-availability diagnostics
reach both modules. If a required source is unavailable, this remains an
observable limitation, not a fabricated answer. Actual project validation is
still pending in the final offline cohort.

NBA001 exposed a raw-binding name collision with an existing Python DBT model.
The binding inventory now recognizes Python model nodes as well as SQL nodes
and seeds; it never overwrites or shadows a declared Python transformation.

F1001 additionally exposes an official-scoring stability issue: its four
evaluated gold relations are dynamic views, and three use ordered LIMIT 20
without a secondary tie key. Four default-connection gold self-matches produced
1, 0, 0, 1. A temporary offline connection wrapper using one DuckDB thread
produced eight consecutive self-matches. Neither the official matcher file nor
the gold database was modified. The final module experiment now records one
scorer-only connection policy (one thread) for both profiles. It does not patch
the product's DuckDB connections or choose the best of repeated candidate
scores. Both F1001 frozen entries passed the final offline gate with this
policy. The scorer CPU watchdog is now uniformly 600 seconds after Divvy001
exceeded the former 180-second self-match allowance; this does not grant more
model requests or alter comparison tolerances. Evidence is
`runs/spider_generalization_20261020/scorer_diagnostic_f1001.json`.

## Accounting, Interpretation and Remaining Work

All HTTP attempts, failures and successful responses are journaled outside
temporary workspaces. Complete HTTP usage, including nested module/repair
calls, is authoritative; historical project-agent-only usage counters are
not sufficient. Cached input is a subset of input. No verified gateway price
is available, so USD cost is unknown, not zero.

The queue runner supports 1-4 isolated processes, an infrastructure watchdog,
per-job offline gates, credential/rate-limit circuit breaking and no automatic
paid task retry. It is separate from the frozen product and shared module
adapter. Runtime progress is written atomically to `progress.json`.

Live corrected status: `runs/spider_generalization_20261020/paired_documented_sources_r1/progress.json`.
Earlier dispatchers are terminal. Their stop records, generated SQL and request
journals remain available for audit; none is silently merged into this run.
The documented-input pair reached the paid dispatch gate, but both first
requests returned HTTP 403 with `insufficient_user_quota` and a provider-reported
remaining balance of approximately CNY -0.004. The circuit breaker stopped new
dispatch after these two requests. Neither module was reached in this pair;
these are infrastructure failures, not zero-accuracy model results. Their usage
is unknown, not demonstrated zero cost. The separate
`offline_documented_cohort_v4` completed all 134 task/profile checks with 109
ready and 25 blocked results before the final compatibility fixes. These are
readiness results, not answer-accuracy measurements. The subsequent
`offline_final_cohort_20261021` process disappeared after its last progress
write at 00:31 on October 21; no matching controller or worker was present
when checked later. Its stale running label was retained for audit and
superseded by an interruption record, not interpreted as a live process.

`continuation_plan_20261021.json` revalidates complete current product, harness
and public-input fingerprints before reusing 20 offline proofs for 10 task
pairs. Only the remaining 57 pairs are scheduled in
`offline_final_continuation_20261021`, with no model calls permitted. No paid
result or correct answer is reused by this continuation procedure.

At this stop, complete accounting across all adaptation phases records 299
requests, 7,758,989 known input tokens, 332,321 output tokens and 377,581 cached
input tokens (included in input), with two unknown-usage errors and no
unfinished requests. No verified USD conversion or remaining USD balance is
available. The machine-readable snapshot is
`runs/spider_generalization_20261020/current_results.json`.
The offline report command `report_spider2_module_generalization.py` writes
audited JSON and Markdown snapshots, including all-attempt pilot accounting
when given `--all-attempts-root`.

`audit_spider2_module_results.py` independently verifies frozen product paths
and hashes, transmitted request budgets/models, the exact generated SQL
artifacts and optional official re-scoring. The first formal pair passed
this audit and reproduced both official correct scores without model calls.
Local profiling also observed full-data export/round-trip checking overhead
after provider001 expanded from three to seven physical relations. End-to-end
latency includes that common DBT adaptation work; it is not pure model time.

Full paired scoring and error analysis are not yet complete. Missing gold,
scorer failure and environment failures must remain separate from wrong
answers. Report submitted/correct/failed/resource-blocked counts, latency and
all-attempt token use together. Do not treat a small successful pilot or the
old 52/60 development score as proof of generalization.
