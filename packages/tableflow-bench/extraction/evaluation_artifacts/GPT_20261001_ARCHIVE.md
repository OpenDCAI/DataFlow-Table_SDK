# GPT formal evaluation archive

This archive preserves the reproducible GPT-5.6-terra Extraction evaluation
artifacts used in the large-scale report.

Included formal runs:

- BIRD-Interact `a-interact`: Run 1, Run 2, and Run 3 (300 tasks and three
  backends per run).
- Spider2-DBT: Run 1, Run 2, and Run 3 (67 locally scoreable tasks and three
  backends per run), including official DuckDB-match score outputs.

The Spider2-DBT per-task temporary workspaces and generated DuckDB files are
intentionally excluded. They are multi-gigabyte, reproducible from the public
benchmark resources and the retained JSONL records, and are not needed to
audit reported metrics. The retained streams include task outcome, latency,
provider-reported token accounting, final error classification, and submission
metadata references.

Cost reconstruction uses each retained record's provider-reported
`input_tokens`, `output_tokens`, and `cached_input_tokens` with the GPT
gateway price table applicable on the run date.
