# Extraction cross-benchmark work, 2026-10-25

This is an engineering evidence note, not paper-ready prose or a new accuracy claim.

## Version boundaries

- The previously frozen lightweight development result remains 52/60. Its source
  is `runs/extraction_goal52_20261019/relational_grain_src`, not the dirty HEAD.
- The last completed fixed62 Spider validation remains 17/62 confirmed correct.
  That result is not replaced by a successful single-task probe or saved-answer union.
- The worklist-first candidate uses the frozen source in
  `runs/spider33_20261025/worklist_validation_r2/frozen_source`. Its new validation
  is incomplete. The current target is improvement beyond 27.4%, striving for
  33%; lower genuine improvements are acceptable. Completion remains unproven.
- The current working-tree interactive agent changes below are not silently
  injected into the frozen Spider experiment.

## Live validation and an identified interruption bug

The original fixed62 admission retained 61 scoreable tasks and one official
reference-self-test timeout (Divvy). The timeout remains unscored in the fixed
denominator; it does not cause paid model dispatch or become a model mistake.
Offline proof identities, public inputs and source hashes are preserved.

The first paid controller's handle and OS processes disappeared. The subsequent
explicitly approved continuation reproduced a concrete local cause: the parent
spend monitor raised `PermissionError` when reading `progress.json` during a
Windows file-sharing conflict. Its cleanup then terminated the controller and
active workers. This second interruption has a saved traceback in
`worklist_validation_unstarted_continuation_r1/supervisor.stderr.log`. It is not
evidence of an API or model failure, and the first interruption's cause is not
independently established by that second traceback.

The continuation supervisor now retries only transient *monitor reads*, within
a bounded window. It does not repeat model calls, reset task budgets or ignore
permanent monitoring failures. Nine focused continuation tests cover prior-start
evidence, retaining the original budget floor, transient file locks and fail-closed
persistent failures.

Current work runs in `worklist_validation_unstarted_continuation_r2`. The original
62 task identities remain the reporting population. At preparation there were
52 never-started tasks, one scored incorrect task, one offline unscored task and
eight interrupted tasks. These counts are not a final model accuracy result.
The interrupted tasks are not retried automatically and their write-ahead
request journals are not relabeled as zero-cost or completed responses.

All continuations use the original observed-account USD20 dispatch floor, not
a fresh USD20 allocation per directory. Four workers, shared20 actual HTTP
calls/task, zero grace and the original generation/scoring policies remain
unchanged. The guard is observed account movement, not a server-enforced billing
cap. In-flight charges may exceed it. The fixed62 combined report explicitly
preserves interrupted and offline-unscored records.

## Authentic historical BIRD evidence

Selectively recovered from private Git commit
`4188f1fa363fa3dfd8a6365337a1c4e8588a227a`; no database dumps were downloaded:

- Archive: `runs/spider33_20261025/bird_crossbench_sources_r1.zip`.
- Archive SHA256: `9fa5cdad30e411d65c8f4f42e63452e5fa2db45902fe445e2c29913f16a85269`.
- 345 append records, exactly 300 task IDs in the original manifest.
- Last non-infra per task reproduces P1 86/300 and P2 58/300.
- Outcomes: 58 P2 passes, 28 P1-only passes, 202 P1 failures without agent
  failure, 12 P1 failures with agent failure.

Observed signals overlap and must not be added as disjoint failed tasks:

| Signal | Tasks | Interpretation |
| --- | ---: | --- |
| SQL trial execution error | 33 | Public runtime feedback exists; a later repair can still succeed. |
| Submission execution error | 46 | Official feedback explicitly contains an execution diagnostic. |
| Generic rejection | 241 | Does not reveal which business interpretation was wrong. |
| Budget exhausted | 8 | Explicit terminal error, not inferred from slow execution. |
| No submission | 3 | No `submit_sql` in the selected trace. |
| Repeated same-phase evidence read | 4 | Can be necessary after mutation; not automatically redundant. |

The generic rejections do not justify claiming every error is a schema-linking,
formula or join problem. Neither these historical metrics nor their successful
repairs establish the current product's BIRD accuracy.

## General changes and zero-cost validation

1. SQL trial execution failures now receive a bounded, typed repair packet using
   only the actual public error. Binding/type errors and a read-only tool boundary
   are distinguished from business ambiguity. This route skips an extra planning
   model call; the normal next-action request decides the SQL and legal action.
   It neither fabricates an answer nor automatically executes a write operation.
2. Unchanged semantic contracts and query specifications are no longer repeatedly
   appended to conversational feedback. Genuine updates and explicit clearing of
   prior context are still transmitted. Error-bearing repair packets are retained.
3. Structured action transport now honors prompt-only JSON mode, adds an explicit
   JSON instruction, consumes an unexpected SSE-framed completion, preserves
   usage from that stream and redacts credentials in bounded error previews.
   Existing bounded transient retries remain bounded; ordinary 400, authentication
   and quota errors are not generalized into retryable failures. Malformed SSE is
   stopped with unknown-usage attribution rather than issuing another request.

The original BIRD test file initially reproduced 9 failures. With the changes,
the BIRD tests, lightweight/generalization regressions and new focused tests
passed together: **233 tests**. These are local tests, not official new BIRD scores.

The 33 real archived `execute_sql` failure events were replayed without a model.
Previously their repair-packet class was `none` for all33. The revised route
emits 5 binding, 1 type, 20 read-only-tool-boundary and 7 other execution errors;
every public error string is preserved. This proves feedback handling, not33
rescued tasks. The public task objective is absent from this archive and was
left empty in this routing-only replay rather than reconstructed from gold SQL.

All60 saved lightweight SQL candidates were re-executed against the local public
inputs using the current engine: 60 executed, 52 matched, zero changed outcomes.
This is an execution compatibility regression, not a fresh model52/60 score.

An additional fresh four-task lightweight smoke uses the first public case in
lexical order across allfour difficulty levels, not score-selected cases. It
has a hard eight-request limit, captures every attempted request and completion,
and stops after transport/unknown-usage failure. It cannot substitute for the
full60 evaluation or establish causal improvement. Its outcome belongs in its
own diagnostic receipt when terminal.

That smoke is now terminal after2actual requests: l0 correct in9.91s; l1
transport timeout at90.29s, unknown response usage. It stopped before l2/l3,
with no retry. This is one scored success, one transport-unscored outcome and
two unstarted tasks, not a meaningful new accuracy comparison. All attempts
remain in its ledger; the timeout is not treated as zero-cost.

## Next quality hypothesis, not injected into the current run

The fresh failed `app_reporting001` submission used8of20requests and four
successful Extraction calls. It was not stopped by the step cap or an execution
failure. Its public missing-model YAML explicitly names upstream relations in
`refs`; the deterministic worklist did not forward those identities in
`dependency_refs`. For example, the public declaration of
`int_apple_store__app_version` names the existing vendored
`apple_store__app_version_report.sql`, but the module-call receipt contains no
public dependency references. This is an observed input-coverage gap, not proof
that filling it will fix the answer.

A separate offline prototype now resolves only explicitly declared, existing,
unambiguous public upstream identities, preserving path and content hashes.
Seven tests reject ambiguous, self-referential, duplicate, malformed or
evaluation-directory inputs. The real public example resolves one upstream
definition without a model call. It does not add a source filter, choose an
answer using scorer data, execute the referenced SQL or modify the ongoing
frozen experiment. Adoption into the formal configuration requires separate
bounded validation; isolated diagnostics do not change the ongoing cohort.

### Declared-reference diagnostic and cost tradeoff

A separate worklist subclass now forwards only explicit public YAML `refs`
through the existing `dependency_refs` module contract. Thirteen offline tests
cover the helper, full tool loop and real ExtractionEntry handoff. Required
columns, all original physical sources and the same shared20 budget are retained.
Ambiguous definitions are not guessed. No external judge or new planning call
is added. The current formal cohort does not use this subclass.

The full62 public-input audit found 48 tasks with an eligible small worklist;
32 missing models across17tasks have existing, unambiguous declared references.
Every used metadata/SQL hash matched the original public-input lock. This is
coverage, not17promised rescues. Median added dependency-graph size was5755
characters, maximum59086 before source-binding reductions. Context expansion
must therefore be measured rather than assumed cheap.

One complete-flow diagnostic on `app_reporting001` started under the standing
inexpensive-test approval, with shared20, no retry and USD1 observed-account
stop-dispatch. It completed3model calls, allHTTP200 and allusageknown, but a
subsequent balance-endpoint query returnedHTTP429 and the diagnostic parent
stopped the worker. No official submission/score exists. The model endpoint's
three successful responses are not evidence of a model-endpoint429 failure.

The three actual request snapshots confirm that exact public upstream code
reached the real module, with35physical aliases still available and no clipped
dependency graph. Their input tokens totaled143668 versus78150 for the same
firstthree baseline module calls; output tokens totaled2784 versus7472. HTTP
span totals were44.08s versus89.58s, but this is not end-to-end latency or a
causal quality result. More input and less generated SQL do not by themselves
prove a lower bill or a better answer. No new score is claimed and the probe
is not automatically retried.

`interruption_accounting.json` closes all3attempts with zero missing journals.
The old report's USD0.163756 account delta is a *cached partial observation*,
not final diagnostic cost; it also includes concurrent formal work. Dollar
attribution remains unknown. The main cohort independently honors the balance
endpoint's Retry-After, withholding new tasks while existing tasks finish.

### Partial matched cohort checkpoint

At2026-10-26 00:02HK, the same frozen candidate had22officially scored tasks and
9correct. Of these,20have a valid baseline outcome: baseline7correct versus
candidate9correct, candidate-only passesGreenhouse andLever, no baseline-only
pass in that completed subset. Two baseline infrastructure-unscored tasks are
not treated as baseline mistakes. This completion-order subset is not random
and cannot establish a whole-cohort gain. No historical correct answers are
merged into the new score; the reporting denominator remains62.

## Inspectable outputs

- `runs/spider33_20261025/bird_crossbench_audit_r1.json`
- `runs/spider33_20261025/bird_execution_feedback_replay_r1.json`
- `runs/spider33_20261025/lightweight_saved_sql_replay_r1.json`
- `runs/spider33_20261025/lightweight_crossbench_fresh4_r1/`
- `runs/spider33_20261025/worklist_validation_unstarted_continuation_r2/combined_progress.json`
- `runs/spider33_20261025/worklist_paired_checkpoint_20261025_2359.json`
- `runs/spider33_20261025/declared_dependency_coverage_r1.json`
- `runs/spider33_20261025/app_reporting_declared_dependencies_one_r1/interruption_accounting.json`

The next decision must use the completed frozen Spider run and its failure
cases, not the union of old correct answers. Fresh official BIRD accuracy still
requires restoring the corresponding task definitions and database service;
archived feedback replay is not a substitute.

## Cross-benchmark continuation, 2026-10-26

The lightweight public BIRD JSONL was retrieved from the
[BIRD team's Hugging Face dataset](https://huggingface.co/datasets/birdsql/bird-interact-lite/blob/7435794/bird_interact_data.jsonl),
without database images or ground truth. The719177-byte source has300IDs and
databases matching the archived manifest. Its SHA256 differs from historical
sampling data, so exact historical question wording is not certified. The
derived file whitelists only instance ID, database and ambiguous public question;
examiner queries, ambiguity answers and future follow-up objectives are removed.
Four tests cover this boundary. It is an input for offline failure hypotheses,
not a restored official evaluator or a newly scored BIRD run.

An additional general interactive guard defect was reproduced: a global alias
map could confuse same-named aliases in different nested SQL scopes, treat CTE
outputs as physical columns, or reject `alias.*`. The guard now resolves only
known physical sources in the owning scope, allows legal correlation and
abstains on derived or unknown schemas. Six executable DuckDB fixtures prove
legal queries are not blocked while a real local-column error is still caught.
The BIRD and interactive regression suite passed159tests after this change.
The ongoing Spider source remains unchanged.

Zero-model replay on643archived submissions with prior public DDL changed7
binding observations: old checker flagged10, revised checker3. All151officially
accepted submissions were unflagged by both. Consequently this replay does
**not** prove7rescued failures; some archived DDL can also be stale after writes.

The main cohort's balance query resumed withHTTP200 at00:15HK and returned
automatically to4workers, without restart or paid task retry. At00:22HK it had
24scored submissions/10correct. The22common valid completed tasks compare
baseline8correct versus candidate10, still onlyGreenhouse andLever as new
passes and no reverse regression in that subset. This remains an incomplete
completion-order checkpoint, not final33% or a completed-cohort improvement.
