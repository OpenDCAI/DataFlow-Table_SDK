# Previous Result Reuse Decision

The prior complete table evaluation is in this repository under ignored local
directories `runs/formal-20260815*` and `runs/formal-20260816*`. The sibling
path `2-Projects/0814-Dataflow_Table` does not contain the corresponding result
summaries.

The historical report is retained in `EVAL_REPORT.md`. It contains DABench 257,
T2RBench 100, and VisEval 300 results for `claude-sonnet-5` using the older
single-run protocol and older Claude Code/Codex adapters. There is no prior
PLOTCRAFT result.

These scores are not reused in the new aggregate because the comparison unit
changed materially:

- every task now requires three valid trials;
- the matrix now includes three generation models;
- T2RBench changed from 100 tasks to a deterministic 300-task sample drawn
  only from the 324 records whose released inputs are present;
- Claude Code and Codex were upgraded to 2.1.251 and 0.151.0;
- VisEval plan parsing, Codex Responses usage attribution, and the uniform
  rate-card cost calculation changed;
- PLOTCRAFT is new.

Old results remain useful only as historical context and regression evidence.
No old row is copied into the 2026-08-29 formal result files or report.
