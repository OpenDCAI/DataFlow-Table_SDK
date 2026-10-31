# Spider module diagnostic: four-request authorization

## Scope

Completed the newly authorized four-request diagnostic. Two previously failed
tasks supplied cached caller input selections: Tickit listings and Marketo email
statistics. Each received one raw-input call and one logical-input call, using
the same current frozen extraction implementation and model settings. Candidate
generation and output-contract enforcement were off. There was no automatic
retry, project-agent planning, additional repair call or formal task rescore.

Only input selections, output signatures and original public task/model
documentation were reused. Cached downstream SQL and reference answers were not
given to the model. Both cached signatures resolve to SELECT-star projections;
their explicit output-column lists were empty. The diagnostic uses the original
project, not all prior agent YAML edits, so it is not a replay of the complete
formal agent session and cannot establish full-task accuracy.

## Observations

| Module | Raw inputs | Logical inputs | Meaning |
| --- | --- | --- | --- |
| Tickit listings | 189,339 rows; 21.08 s | 192,497 rows; 19.81 s | Both execute, but both differ from the post-hoc reference population of 177,417 rows. |
| Marketo email statistics | 79 rows; 17.15 s | 79 rows; 14.55 s | Both execute. Raw version fills missing aggregates with zero; logical version leaves 76 of 79 rows' metric fields NULL. |

The logical Tickit query really used the prepared seller relation, but LEFT
JOINs still retained unmatched listings. Preserving the selected upstream input
does not by itself enforce its membership on the driving result. The raw query
also omitted five reference-named fields; the logical query omitted two. These
reference checks were made only after paid generation ended and were never used
to repair or select a candidate. Tickit requires another model as well, so this
single-module diagnostic is not an official task score.

Marketo's output differences demonstrate unresolved missing-value semantics.
The short public instruction does not explicitly prescribe zero versus NULL for
templates without sends. Neither faster execution nor replacing NULL with zero
is sufficient evidence of correctness; no unsupported claim of a new correct
task is made. Its generated intermediate model is not the final table checked
by the official task scorer.

Both logical queries exactly matched their expanded raw-source SQL as full
row bags: zero differences. This validates preparation/expansion consistency,
not the business logic of either generated query.

## Accounting And Integrity

- Actual upstream requests: 4 started / 4 completed, one per cell; zero HTTP
  errors, zero unknown-usage responses and no paid retries.
- Provider-reported prompt/output tokens: 328,434 / 6,242. These are usage fields,
  not independently verified token counts or per-request dollar invoices.
- Observed account balance: USD235.207346 before, USD235.131862 after.
  Observed debit: **USD0.075484**, using the existing 500,000 quota/USD conversion.
- Cumulative improvement-investigation account delta: USD21.104006, with
  1,338 started/completed requests. Historical errors remain included.
- The original diagnostic script failed to create candidate directories before
  saving the first three results. Those raw reports retain the OSError; all four
  saved SQL queries were subsequently executed offline, with candidate outputs
  and separate replay evidence preserved. No replacement model calls were made.
- The run's 67 runtime files were hash-verified and sealed before repairing that
  save-directory bug. Raw reports were not overwritten. The replay audit records
  their hashes and distinguishes generation success from artifact-save failure.
- Separate offline tests verify the total/per-cell request guard, error counting,
  redirect disabling, transport-retry disabling and rejection of other API routes.

Evidence directory:
`runs/spider33_20261022/four_call_diagnostic_r1/`.
Use `offline_replay_audit.json` for recovered execution results, `report.json`
for the immutable original run, and `terminal_runtime_evidence.zip` for its code.
Each paid request has durable `attempt-starts` and `usage-ledger` entries.

## Decision

### Subsequent Offline Scope Correction

The next offline audit identified a further limitation of this probe: the real
connector supplies both model-contract column names and the caller's SQL proposal
as explicitly untrusted context. This probe omitted the proposal by design, but
also derived `required_columns` only from the cached SELECT projection. Both
projections were SELECT-star; Marketo actually already had nine declared public
column names, which the probe left out of that argument (its contract was still
present in semantic context). Tickit's caller history additionally proposed YAML
repairs declaring fourteen output fields before its listings write; the original
project-only probe did not replay them.

`contract_handoff_audit_r1.json` examines85 first-write records:3 have changed
field lists under reconstruction of prior YAML action intent. These are not85
independent tasks, and proposed writes are not proof of successful historical
writes. The complete call boundary was not captured then, so the remaining
uncertainty cannot be removed by treating reconstruction as observed execution.

The four calls remain a real, symmetric input-policy diagnostic, but are not a
faithful production-connector replay. Do not use their missing-field behavior to
claim production ignores its contracts, or their outcomes to rank the current
product. The reusable probe now respects declared columns first and explicitly
labels its incomplete connector-context scope. No paid rerun was made.

The connector now writes a hash-verified public input packet immediately before
the real Entry call when artifacts are enabled, and records small metadata even
without full artifacts. It contains the actual question, required columns,
semantic context, explicit contract options and input aliases, not API keys or
extra source row dumps. Unique filenames preserve snapshots across restarts.
This is local observability, not a prompt, answer, budget or scoring change.

Follow-up verification:48 connector/contract/input-scope regression tests passed,
including exact Entry argument snapshots before failure and non-overwrite on
restart. Three request-guard tests passed. The corrected zero-call preflight
retains Marketo's nine declared columns and labels itself module-only, not a
formal replay. Paid launch now refuses that incomplete context before loading
credentials or requesting quota. Historical four-call reports were not changed.

Do not scale this treatment into another paid cohort on this evidence. The
best established full fixed-cohort result remains **16/62 (25.8%)**; the 33%
objective is not achieved. The original 62 paired comparison stays closed, and
ATP Tour is not retried. The four-request authorization is exhausted.

The next useful offline investigation is explicit, caller-supported semantics
for result membership, required output names and missing aggregates, rather
than larger prompts or more candidate attempts. Such constraints must come from
the actual request/public contract, not hidden reference counts, guessed join
types, blanket NULL filling or task-specific repair rules. Any further paid
validation needs a new explicit authorization.
