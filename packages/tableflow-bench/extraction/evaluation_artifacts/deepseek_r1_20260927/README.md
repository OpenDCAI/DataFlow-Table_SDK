# DeepSeek-v4-flash r1 Result Summary

This directory contains compact, public-facing summaries of the first
DeepSeek-v4-flash extraction evaluation run. It intentionally excludes all
datasets, credentials, DuckDB databases, per-task workspaces, and raw model
responses. The evaluation scripts regenerate the detailed records locally.

## BIRD-Interact

The run uses the fixed 300-task `a-interact` manifest, official PostgreSQL
services and scorer, and the same `action-json` protocol for Our Extraction,
Claude Code, and Codex. Scores use all 300 tasks as the denominator.

| Agent | P1 | P2 | Reward | Mean latency |
| --- | ---: | ---: | ---: | ---: |
| Our Extraction | 74/300 (24.7%) | 50/300 (16.7%) | 66.8 | 136.9 s |
| Claude Code | 22/300 (7.3%) | 14/300 (4.7%) | 19.6 | 252.6 s |
| Codex | 31/300 (10.3%) | 22/300 (7.3%) | 27.9 | 265.8 s |

## Spider2-DBT

The accepted r1 result applies the shared 20-model-step limit and zero grace
policy to recovery records. Candidate delivery counts are reported separately
from full-task DuckDB-match accuracy. One already-valid Claude Code `mrr002`
candidate is retained from the earlier r1 record; all other non-deliveries were
rescanned under the strict harness.

| Agent | Delivered | Official correct | Full-task accuracy |
| --- | ---: | ---: | ---: |
| Our Extraction | 43/67 | 11 | 16.4% |
| Claude Code | 57/67 | 16 | 23.9% |
| Codex | 44/67 | 8 | 11.9% |

See `deepseek_r1_summary.json` for machine-readable values and local source
paths. The scripts in `scripts/` provide resumable execution, protocol bridges,
step budgeting, usage accounting, scoring, and queue monitoring.
