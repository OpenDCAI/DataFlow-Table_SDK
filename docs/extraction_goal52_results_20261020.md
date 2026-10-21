# Extraction Development Result: 52/60

## Result and Scope

The unchanged 60-task HDRBench development cohort completed with **52 correct
(86.7%)**, compared with the preceding best complete run's 46/60 (76.7%). All
60 final SQLs execute. This is one fresh complete run, not a union of prior
successes. The questions, scorer, denominator and original 15-family/four-level
task manifest were not changed. Each task has exactly one new result record.

This cohort has been repeatedly used for development. It is not held-out
evidence of generalization, nor a guarantee that every new invocation obtains
52/60. The sequential comparison is not a randomized repeated experiment.

| Metric | Prior complete baseline | New complete run |
| --- | ---: | ---: |
| Correct | 46/60 (76.7%) | 52/60 (86.7%) |
| Executable SQLs | 60/60 | 60/60 |
| Mean final-attempt latency | 13.48 s | 14.76 s |
| Mean including all task attempts | 15.01 s | 14.76 s |
| P50 / P90 latency | 7.64 / 27.36 s | 7.87 / 30.54 s |
| API requests | 70 | 63 |
| Request failures / unknown usage | 1 / 1 | 0 / 0 |
| Reported input tokens | 199913 | 149493 |
| Reported output tokens | 39979 | 47426 |
| Cached input (included above) | 63921 | 17180 |
| Uncached input | 135992 | 132313 |
| Journal wall span, two workers | 534.64 s | 445.12 s |

The new run increases final-attempt mean latency by about 9.4%; including the
baseline's failed transport attempt changes the comparison. Input tokens and
request count decrease, but output tokens increase and cache reuse differs.
There is no verified gateway price, so neither dollar cost nor dollar savings
is claimed. Cached input is a subset of total input, not additional tokens.

| Variant | Correct |
| --- | ---: |
| l0 | 14/15 |
| l1 | 14/15 |
| l2 | 13/15 |
| l3 | 11/15 |

## Mechanisms and Tradeoffs

The validated opt-in configuration combines format-adaptive context, bounded
column-label hypotheses, corroborated relationship-role repairs, an explicit
single-entity extremum tie convention, and a conservative descriptive-text
preference. All extra semantic-planning/review model calls are disabled.
Existing evidence-driven repair remains available after execution failure or
an empty result; the new run invokes that fallback on three tasks.

The last change extends identity recognition to anonymous keys already used in
a complete, unique-parent/full-child-coverage JOIN. It preserves filters,
ranking and joins, and only applies the declared single-entity tie policy.
It does not invent new joins, recover hidden field labels or fit numeric key
offsets. Ambiguous, incomplete, lossy, outer and self-join cases are skipped.

The new run records four local edits. Replaying their original SQLs without
those edits shows four rescued answers and no regressions, with zero extra
model calls. The overall sequential comparison gains eight tasks and loses
two, for a net gain of six. Differences in model generation and routing mean
that the net six cannot all be causally attributed to the last code change.

These features are exposed through the real public ExtractionEntry API, not a
benchmark-specific answer generator. They remain opt-in; application defaults
were not silently switched to a heuristic field/tie policy.

```python
from tableflow.extraction import ExtractionEntry

entry = ExtractionEntry(
    model_name="claude-sonnet-5",
    fast_model_name="claude-sonnet-5",
    fast_api_base=existing_api_base,
    fast_api_key=existing_api_key,
    pipeline_mode="hybrid",
    repair_mode="evidence_v2",
    fast_context_mode="format_adaptive",
    fast_column_alignment=True,
    fast_role_bridge=True,
    fast_singular_grain=True,
    fast_descriptive_binding=True,
)
# Provide datasource_specs, question and required_columns to entry.extract().
# Configure the SDK repair provider environment as for the existing integration.
```

## Remaining Errors and Qualification

Eight scored errors remain: four mountain-photo variants with a documented
question/reference conflict, apartment l2 anonymous output/measure binding,
royal l3 property binding, store l3 source/relationship selection, and workshop
l3 source/relationship selection. The four conflicting references remain
scored as errors; there is no denominator adjustment or injected height filter.

The reference also has weak all-null outputs. In particular, the passing royal
l2 query selects the attraction's Description as Royal_Family_Details; both
the selected and expected properties are null on the matched records. Its
official match is retained, but does not prove correct semantic field binding.
The new full run contains no explicit constant-NULL SQL projection. Neither
runtime rules nor scoring were changed to manufacture null answers.

Local descriptive binding is a declared type preference, not a field-meaning
proof. Likewise, a stable identity tie convention cannot resolve a genuinely
underspecified business requirement. Explicit caller documentation takes
precedence. New data and held-out questions are needed before a paper-level
generalization claim.

## Verification and Reproduction

Run directory: `runs/extraction_goal52_20261019/relational_grain60`.
Frozen runtime: `runs/extraction_goal52_20261019/relational_grain_src`.
The runtime and current workspace match all 39 recorded Python-file hashes.
All records identify that frozen public ExtractionEntry implementation.
All 63 requested/reported model names are claude-sonnet-5; underlying gateway
weights cannot be independently verified. No model switch occurred.

The offline audit reexecutes all 60 final SQLs. Saved scores, reexecuted scores,
and result multisets all reproduce. IEEE missing NaN and null are normalized
only for the audit comparison; the literal string "NaN" is not treated as null.
The original saved results and scorer are unchanged. Reference SQL and hidden
manifests are accessed only by the network-disabled retrospective audit, not
by the runtime agents.

The relevant focused suite has 302 tests, all passing in the final full-suite
execution. The entire archived extraction suite reports 484 passed and nine
failed; those nine are the existing BIRD interactive protocol tests, not the
lightweight SQL path. The interactive-agent file hash is unchanged from the
46/60 baseline. No all-tests-green claim is made. Full test evidence is saved
as `offline_tests.xml` in the run directory.

Inspect `error_audit.json`, `local_guard_audit.json`, `comparison.json`,
`run_config.json`, `records.jsonl`, `attempt-starts`, `usage-ledger` and
`completion-samples` inside the run directory. The comparison also has an MD
companion. The accounting report is
`runs/extraction_goal52_20261019/accounting.json`.

The goal52 trial root totals 700 requests, including rejected experiments and
failed attempts: 3882938 input, 593891 output, 966686 cached input, six request
errors with unknown usage, and no unfinished journal entries. This excludes
the separate preceding reference-run expenditure. Unknown failed-request
usage is not zero cost.

```powershell
.venv\Scripts\python.exe packages/tableflow-bench/extraction/scripts/run_extraction_baseline.py `
  --bench-root packages/tableflow-bench/extraction/data/hdrbench_baseline15 `
  --output runs/your_new_independent_run --limit 15 --levels l0,l1,l2,l3 `
  --workers 2 --context-mode format_adaptive --column-alignment --role-bridge `
  --singular-grain --descriptive-binding --request-timeout 90 --max-infra-errors 1 `
  --capture-completions --target-correct 52 `
  --source-root runs/extraction_goal52_20261019/relational_grain_src
```

Use the existing authorized BIRD_API_BASE and BIRD_API_KEY environment variables;
do not embed credentials in the command or report. Every new run uses a new
output directory. The target-correct option may stop a future candidate as
incomplete if 52 becomes impossible; it does not omit errors from a full score.
