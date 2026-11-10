# Claude Sonnet 5 Three-Run Summary

This directory contains the machine-readable summary for the archived Claude
Sonnet 5 BIRD-Interact and Spider2-DBT evaluations. It is derived from the
canonical result streams retained under `results/`; raw benchmark datasets and
copied DuckDB submission files are intentionally excluded.

## BIRD-Interact

| Run | Our Extraction | Claude Code | Codex |
| --- | --- | --- | --- |
| r1 | P1 28.7%; P2 19.3%; reward 0.259; mean latency 93.0 s | P1 9.7%; P2 6.3%; reward 0.087; mean latency 195.6 s | P1 13.7%; P2 8.0%; reward 0.120; mean latency 147.7 s |
| r2 | P1 33.3%; P2 21.0%; reward 0.296; mean latency 149.3 s | P1 11.0%; P2 8.0%; reward 0.101; mean latency 193.1 s | P1 12.7%; P2 9.3%; reward 0.117; mean latency 218.2 s |
| r3 | P1 10.7%; P2 7.0%; reward 0.096; mean latency 139.4 s | P1 9.0%; P2 5.7%; reward 0.080; mean latency 178.9 s | P1 9.3%; P2 5.7%; reward 0.082; mean latency 217.8 s |

## Spider2-DBT

| Run | Our Extraction | Claude Code | Codex |
| --- | --- | --- | --- |
| r1 | 49 delivered; 8/67 correct (11.9%); candidate 16.3% | 48 delivered; 8/67 correct (11.9%); candidate 16.7% | 43 delivered; 7/67 correct (10.4%); candidate 16.3% |
| r2 | 45 delivered; 10/67 correct (14.9%); candidate 22.2% | 52 delivered; 13/67 correct (19.4%); candidate 25.0% | 36 delivered; 5/67 correct (7.5%); candidate 13.9% |
| r3 | 42 delivered; 8/67 correct (11.9%); candidate 19.0% | 50 delivered; 5/67 correct (7.5%); candidate 10.0% | 32 delivered; 5/67 correct (7.5%); candidate 15.6% |

See `claude_final_summary.json` for the complete per-run latency, token, and
estimated-cost fields.
