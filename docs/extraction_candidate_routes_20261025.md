# Candidate routes and fixed-cohort failure profile

## Closed route experiments

The documentation fix is retained, but it does not prove a task-level gain.
This follow-up tested two architecture hypotheses without launching a cohort.

### Execute the outer agent's SQL rather than regenerate it

Two saved Google Play histories were replayed. Original public inputs and
historical candidates remained immutable. The recorded native results were
rebuilt and verified using complete output multisets, including duplicate rows
and NULLs, before any comparison with alternative outputs.

The literal translator refused these DBT drafts because of unsupported macros.
The installed DBT compiler handled their public dependency closures instead:

- The latest caller draft built the device report but failed the country report
  with an actual Binder error: an upstream result exposes no `country` column.
- The earlier fixed62 caller draft built both reports, but still scored zero.
- Rebuilt native baselines reproduced both original output tables exactly and
  also scored zero. No candidate was selected using its official score.

Posthoc aggregate scorer diagnostics, never supplied to a model, showed that
the original device report passed. Country mapping and cumulative store metrics
were still wrong. Compilation alone is therefore not an adequate selector.
These replays used zero model requests and are not fresh accuracy results.

### Use verified public upstream inputs instead of rebuilding staging logic

An experimental input selector followed DBT ancestor metadata and retained only
unchanged public model/seed resources with declared columns. Agent-written
outputs and their dependants were excluded. Public files/configuration matched
the original input locks, all 36 original database relations remained identical,
and exported Parquet files matched source multisets exactly. The original seed
was independently checked against the official starting database.

This reduced the actual Entry schema from 36 raw inputs/466 columns to six
prepared public inputs/54 columns. No answer table, score label or reference
value was provided as an input. Both real Entry prompt preflights passed with
HTTP blocked. Runtime, complete prompts and source inputs were frozen.

One new two-model candidate was then generated, not a two-arm experiment:

| Model | Actual model requests | Output rows | Entry execution |
| --- | ---: | ---: | --- |
| Country report | 1 | 10 | Succeeded |
| Device report | 1 | 10 | Succeeded |

The common transport enforced two actual requests total, one per model, no
retry or expansion, USD1 observed stop and USD50 reserve. Both calls returned
HTTP200 with known usage. Known input was 28547 tokens, output 3087, cached input
4070. Observed account delta was USD0.032254. All calls are terminal.

Both newly generated outputs were materialized together after dropping both
historical target tables from the isolated build copy. A historical successful
device report was not reused. The unchanged official scorer returned zero.
The queries anchored their report population on installs and omitted rows
unique to other metric inputs. Smaller schemas and executable SQL did not
translate into better task correctness. Do not enable this route by default.

## Fixed62 error analysis

All original task outcomes were profiled offline, in subprocesses with two
local workers and bounded diagnostics. Models and candidate generation never
received reference data. Reports retain aggregate differences, not reference
row values. Neither official results nor benchmark data were edited.

Among the 42 original valid failures:

| Diagnostic category | Tasks | Meaning and limits |
| --- | ---: | --- |
| Population or grain mismatch | 15 | Every official alternative has at least one output with different row counts; not proof of a specific root cause. |
| Missing required table | 9 | At least one scored output is missing in every official alternative; other output errors may also coexist. |
| Values or mixed mismatch | 14 | Wrong values at matching row counts, or different types of mismatch across alternatives. |
| No submission | 3 | No canonical candidate to inspect. |
| Invalid candidate relation | 1 | F1 has a recursive `finishes_by_driver` view that cannot be read. |

The categories are mutually exclusive for the profile's reporting priority,
not an assertion that each task has only one underlying bug. For example,
Greenhouse's application report passes but its job report is absent; the task
as a whole remains incorrect. A model output filename is not proof that every
requested model has been implemented and materialized.

Fifteen original correct tasks reproduced during detailed profiling. Detailed
diagnostics for two other originally correct tasks, Divvy and Tickit, hit the
90-second diagnostic limit and were not retried. Their existing correct scores
remain unchanged. Three original transport-unknown tasks remain separately
unscored. Consequently the formal result stays 17 confirmed correct over fixed62,
not 15/62, and the target of at least 33% is still unverified.

Next investigation should check public task completion contracts and the
writeback/view path, then validate grounded population handling. Do not infer
that all nine missing outputs are harness bugs, and do not turn reference table
names or counts into generation rules. No production route was promoted on the
basis of these failed architecture probes.

## Evidence and accounting

- `runs/spider33_20261025/project_sql_candidates_google_play_r2/report.json`
- `runs/spider33_20261025/project_sql_candidates_fresh_google_play_r1/report.json`
- `runs/spider33_20261025/frozen_google_play_score_diagnostics_r1.json`
- `runs/spider33_20261025/public_ancestor_inputs_google_play_r2/prepared.json`
- `runs/spider33_20261025/public_ancestor_entry_r1/{manifest,report,closed}.json`
- `runs/spider33_20261025/public_ancestor_entry_r1/local_build/report.json`
- `runs/spider33_20261025/fixed62_failure_profile_r2/report.json`

Cumulative request accounting: 3267 starts, 3267 terminal records, zero
unfinished, ten historical HTTP errors/unknown usages. Known input 68102179,
output 2685826, cached input 12481864. The overlapping-history observed delta
USD63.023630 is not this experiment's cost or a reconciled per-request invoice.
Last observed balance was USD193.212238 at 2026-10-25 13:03:09 Hong Kong time.
No paid process remains active. Nine focused offline tests passed for ancestor
provenance, exact historical reconstruction, recursive-view error attribution,
and the reused bounded-call executor.
