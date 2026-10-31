# Documentation handoff and metric consistency

## Verified issue and implementation

The DBT adapter serializes column descriptions to JSON before retrieving literal
`doc(...)` references. The old regex inspected the serialized bytes, so double
quoted references were escaped and missed. Single quoted references still worked.
This is a local retrieval bug, not a model or gateway diagnosis. The outer agent
could still read public project files; the omission specifically affects the
Extraction module handoff, not necessarily all information available to the agent.

`documentation_references` now traverses decoded JSON string values. It does not
render Jinja, scan JSON keys, repeatedly unescape text, or read evaluation answers.
The existing 6000-character and 24-block retrieval limits remain unchanged.

Zero-model audit of 131 captured module requests from 51 tasks in the fixed62
validation found 16 requests with added definitions across seven tasks:
app_reporting002, apple_store001, google_play001, hubspot001, marketo001,
workday001 and workday002. This is not 131 fresh model calls or 51/62 accuracy.
All retrieved files match the original public-input locks. Bounded retrieval
also displaced two old blocks in one HubSpot request; the audit records this,
so this change is not described as a strict superset for every input.

A generic result observer now recognizes an exact, unconditional documented
subtraction sentence, with source provenance. It checks at most four equations
and 10000 returned rows. Missing, nonnumeric, nonfinite or ambiguous values are
unverified; conditional or conflicting definitions are not interpreted.
It never repairs data, rejects a query, invents a missing business rule or makes
an additional model call. Passing an equation is not proof of task correctness.
The module propagates observations to the existing caller feedback loop.

The complete adapter -> real ExtractionEntry -> generation prompt -> result
feedback path is tested with blocked HTTP and a stubbed model response. The same
incorrect answer is retained with a warning and exactly one generation.
216 targeted regression tests passed. One 10000-row equation took a median
0.043 seconds over five local repetitions; this is a microbenchmark, not latency
evidence for a full task.

## Closed experiments and limits

The preceding Google Play complete-task pair closed with 12 and 13 requests,
respectively. Both submitted and both scored zero, without transport errors.
Observed account delta was USD0.929088. The contract-first result had documented
net-install inconsistencies in 10/10 country rows and 5/10 device rows. The new
observer reproduced these counts on the immutable saved candidate databases.
The old proposal result had no observed equation violations but still scored
zero. Thus this observer cannot serve as a complete answer selector.

The documentation-only one-shot comparison then reused the actual first native
country-report request and verified the pristine 36-table source export against
that invocation. The question, schema, planning evidence, system message and
generation settings were held fixed; only retrieved documentation changed.
Both requests used the same explicit 8192 token request setting. This is not a
guaranteed provider billing cap. No model or scorer answer selected the inputs.

| Arm | Calls | Local SQL execution | Rows | Equation violations | HTTP time |
| --- | ---: | --- | ---: | ---: | ---: |
| Original documentation | 1 | Succeeded | 10 | 0/10 | 30.67 s |
| Repaired documentation | 1 | Succeeded | 10 | 0/10 | 27.11 s |

The original-documentation SQL used `total_user_installs` for
`total_device_installs`, and daily uninstalls for cumulative uninstalls. The
repaired-documentation SQL instead accumulated the daily device install and
uninstall measures. This is one observed improvement in source/measure choice,
not proof of complete business correctness or generalization. Both still use
the install table as the LEFT JOIN anchor and partition cumulative measures by
`_file`; those choices have not been established as correct. There was no
full-task submission or official scoring of this component comparison.

Both calls closed with HTTP200 and known usage. Known input was 60566 tokens,
output 3314 tokens, cached input 3182 tokens. Observed account delta was
USD0.059418. The diagnostic is terminal and cannot restart automatically.

## Accounting and next decision

The formal result remains 17 confirmed correct over fixed62, with three transport
unknowns. No component output or saved-artifact replay is merged into that score.
The 33% target remains unverified.

Cumulative accounting now has 3265 starts, 3265 terminal records, zero unfinished
requests, and ten historical HTTP errors/unknown usages. Known input is 68073632,
output 2682739, cached input 12477794. Observed overlapping-history account delta
is USD62.991376, not this experiment's cost and not an independently reconciled
per-request invoice. Last observed available balance was USD193.244492 at
2026-10-25 12:30:24 Hong Kong time. No paid process remains active.

Next quality validation should test whether the repaired input plus feedback
actually changes an entire failed task within the same shared20 request budget.
Do not launch another full cohort solely because the module's measure choice
improved in this one pair.

Evidence:

- `runs/spider33_20261025/documentation_reference_audit_r3.json`
- `runs/spider33_20261025/saved_metric_equations_r1.json`
- `runs/spider33_20261025/documentation_handoff_pair_r1/manifest.json`
- `runs/spider33_20261025/documentation_handoff_pair_r1/report.json`
- `runs/spider33_20261025/documentation_handoff_pair_r1/closed.json`
- `runs/spider33_20261024/model_scope_transfer_google_play_r1/paid_execution/report.json`
- `runs/spider33_20261022/cumulative_accounting.json`
