# Latest Our campaign: partial checkpoint

This is an incomplete progress checkpoint, not a final paper result.

Target: Our only, two benchmarks, three models, three independent repeats. Prior Claude Code/Codex results remain historical baselines. The measured product is frozen at e144894; scheduling/transport fixes do not change inference logic.

- Claude R1 is retained in ../latest_our_claude_r1_20261101/summary.json.
- claude_r2_partial_1945.json is the November 5, 19:45 HKT checkpoint.
- campaign_matrix.json explicitly lists all 18 benchmark/model/repeat units, including those not yet run.
- R2 BIRD recovery retains all valid correct and wrong outcomes; previous infrastructure attempts remain counted.
- Spider project-task successes may reuse supplied inputs, as in the R1 protocol. They are not all new SQL-inference successes.
- Final scoring, per-run latency, usage totals and three-run statistics remain pending. Do not compute a final mean by treating missing repeats as zeros.
- Usage-unknown errors and in-flight calls are retained in audit records, not assigned zero cost. Account movement is not a provider invoice.
- No datasets, ground truth, model request payloads or credentials are included here.
