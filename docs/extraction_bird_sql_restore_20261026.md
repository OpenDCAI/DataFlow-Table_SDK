# BIRD-SQL Restoration and Fresh Source Comparison

## Dataset Identity

The user-provided `C:/Users/Zhu_yehang/Downloads/dev_20240627` contains
1,534 BIRD-SQL development questions and 11 SQLite databases. All 11 databases
were extracted from its original archive, without overwriting an existing
destination. No email request or Docker service is needed for this dataset.

There are two distinct historical records:

- The old workspace's `bench/run_bench.py` explicitly loads `dev_20240627` for
  its lightweight BIRD-SQL option. This confirms compatibility, not that every
  archived BIRD experiment used this dataset.
- Remote archive `origin/archive/claude-final-results-20261008`, commit
  `4188f1fa363fa3dfd8a6365337a1c4e8588a227a`, contains
  `packages/tableflow-bench/extraction/BIRD_INTERACT_LITE_EVALUATION_REPORT.md`.
  Its formal experiments use BIRD-Interact and P1/P2/reward. Those numbers are
  not comparable to BIRD-SQL execution accuracy.

The old lightweight runner imports a legacy ExtractionRunner rather than the
current SDK. No comparable old BIRD-SQL result file was located in its local
results directory. A new paired test is therefore preferable to claiming a
historical accuracy improvement across different tasks or adapters.

## Fixed Comparison

Run directory: `runs/bird_sql_20261026/source_pair_r2`.

| Item | Setting |
| --- | --- |
| Cohort | Lowest question ID per database/difficulty: 33 fixed questions |
| Control | Frozen Extraction source from the saved 52/60 development profile |
| Treatment | Frozen current Extraction source |
| Shared infrastructure | Same current core/data loading, gateway, model and public inputs |
| Model | Configured `claude-sonnet-5` |
| Input | Original question, public evidence, explicit access to every SQLite table |
| Extraction | Real SDK ExtractionEntry; hybrid, format-adaptive context |
| Options in both arms | Column alignment, role bridge, singular grain, descriptive binding |
| Bounds | 20 real model requests/job, 8,192 output-token ceiling, 600s/request |
| Local protection | 1,800s infrastructure watchdog; two isolated workers |
| Spending | Stop dispatch at observed account movement $3; preserve $50 reserve |
| Retry | No automatic retries; no historical answer merging |

The fixed 33-task cohort is diagnostic, not an estimate of full BIRD accuracy.
The reference SQL is used only by local grading, never included in generation
inputs. Frozen sources and runtime hashes are retained with the experiment.

Two fixed questions (0 and 89) were first run in both arms. All four jobs and
their usage records closed normally. The remaining 31 question pairs continue
under the same cohort and original account-spending window. The first two
pairs are not replaced based on correctness.

After nine completed jobs (ten model calls), quota GET requests returned HTTP
429 while every recorded model request returned HTTP 200 with known usage.
The coordinator stopped dispatch and drained the remaining job. Its final quota
GET also failed, exposing a local bug that prevented writing a closing file.
The quiescent progress checkpoint, all nine records and all ten paired request
start/terminal events were preserved and checked before recovery.

Only coordinator accounting/scheduling was revised: quota checks now occur no
more often than every 120 seconds, read-only failures have bounded 120-second
backoff, checkpoints are atomic, and closure is saved even if the final quota
read fails. `coordinator_recovery_revision.json`, a new runtime lock and a source
archive preserve the revision; the original runtime lock/archive are unchanged.
Neither Extraction source snapshot, model request worker nor scorer changed.
Recovery dispatches only the never-started 57 jobs, against the original $3
window; it does not retry valid errors or interrupted model requests.

## Scoring and Accounting Boundaries

Primary SQLite EX follows the exact unordered row-set comparison used by the
official BIRD evaluator: values and column positions are preserved; empty sets
can match. This local implementation is not a claim that the full official
benchmark was run. The old runner's case-folded/trimmed and nonempty-only rule
is retained solely as a separately labelled legacy diagnostic.

The SDK's local execution uses DuckDB over loaded source tables. Generated SQL
may therefore use a dialect that fails in SQLite. Actual returned-table match
is checked independently against the reference result when the full delivered
table is available. Do not silently rewrite generated SQL, call a dialect error
a semantic error, or substitute this second metric for SQLite EX.

Every real attempt has a request-start event and a terminal usage/error event.
Reporting includes started requests without final task records, unmatched IDs,
unknown usage, HTTP errors and tokens. Account movement is recorded separately
from token estimates; it is not an itemized invoice and can include concurrent
account usage or delayed posting. In-flight requests are not yet missing costs.

## Reproduction

The source/runtime lock must remain unchanged during the paid run.

```powershell
$env:PYTHONPATH='src;packages/tableflow-bench/extraction/src;experiments/spider33'
# Already launched once. Do not invoke again against the same paid directory.
.venv/Scripts/python.exe experiments/bird_sql/run_pair.py --run-models --continue-unstarted

# The first continuation stopped on quota GET 429. Its audited one-time recovery
# was already launched; this command must not be invoked a second time.
.venv/Scripts/python.exe experiments/bird_sql/run_pair.py --run-models --resume-unstarted

# Read-only refresh; no model calls.
.venv/Scripts/python.exe experiments/bird_sql/report_pair.py `
  runs/bird_sql_20261026/source_pair_r2 `
  --output runs/bird_sql_20261026/source_pair_r2/readout
```

Data extraction, scoring, accounting recovery and report tests: 19 passed. Summaries are written to
`readout.json` and `readout.md`; their state field distinguishes a partial run
from a completed one. No accuracy-improvement claim is justified by smoke tests.
