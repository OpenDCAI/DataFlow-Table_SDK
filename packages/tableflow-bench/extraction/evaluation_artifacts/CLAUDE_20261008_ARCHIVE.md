# Claude Sonnet 5 Evaluation Result Archive

This archive preserves the compact canonical records for the three Claude
Sonnet 5 extraction evaluation runs completed through 2026-10-04. It excludes
benchmark datasets, DuckDB submission copies, temporary workspaces, provider
credentials, and diagnostic-only pilot runs.

| Benchmark | Runs | Retained evidence |
| --- | --- | --- |
| BIRD-Interact `a-interact` | r1, r2, r3 | Backend JSONL streams, preflight, batch status, and queue state |
| Spider2-DBT | r1, r2, r3 | Backend JSONL streams, submission metadata, official DuckDB-match scores, usage ledgers, preflight, and queue state |

The BIRD-Interact protocol is the official 300-task manifest with headless
agents. Spider2-DBT uses the shared 20-model-step, zero-grace harness. The
Spider archive intentionally omits copied `.duckdb` submissions: they are
reproducible local artifacts and account for more than 19 GiB, while the
retained scores and metadata provide the audit trail for each submission.

For BIRD, consumers should aggregate the append-only JSONL stream by task ID
and backend and select the latest non-infrastructure record. For Spider r3,
records remain partitioned under `workers/`; all worker streams are retained.
`claude_final_summary.json` records the reported figures and source paths.
