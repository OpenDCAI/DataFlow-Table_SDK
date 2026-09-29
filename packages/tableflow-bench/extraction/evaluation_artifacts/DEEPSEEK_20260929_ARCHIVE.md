# DeepSeek Evaluation Result Archive

This archive preserves the compact, canonical DeepSeek-v4-flash evaluation
records as of 2026-09-29. It intentionally excludes benchmark datasets,
per-task temporary workspaces, and copied submission projects.

## Included Runs

| Benchmark | Runs | Retained evidence |
| --- | --- | --- |
| BIRD-Interact `a-interact` | r1, r2, r3 | Canonical backend JSONL streams, preflight results, batch status, and queue state |
| Spider2-DBT | r2, r3 | Canonical backend JSONL streams, official DuckDB-match scores, preflight, queue state, and provider usage ledgers |

The canonical stream is append-only. Consumers must aggregate by task ID and
use the latest non-infrastructure record for the corresponding backend. The
Spider2-DBT records use the common 20-model-step, zero-grace harness.

The repository script `scripts/prune_evaluation_artifacts.ps1` documents the
cleanup policy used after archival: it retains these canonical streams while
removing only reproducible worker workspaces, submission copies, and stale
temporary DBT directories.
