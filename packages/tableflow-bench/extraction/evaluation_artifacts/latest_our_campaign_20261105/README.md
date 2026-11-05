# Latest Our campaign: partial checkpoint

This is an incomplete progress checkpoint, not a final paper result.

Target: Our only, two benchmarks, three models, three independent repeats. Prior Claude Code/Codex results remain historical baselines. The measured product is frozen at e144894; scheduling/transport fixes do not change inference logic.

- Claude R1 is retained in ../latest_our_claude_r1_20261101/summary.json.
- claude_r2_partial_1945.json is the November 5, 19:45 HKT checkpoint.
- claude_bird_r2_partial_130_20261106.json supersedes its BIRD progress counts with 130 valid outcomes, P1 24, P2 17 and reward sum21.9. It includes per-task metrics, retained retry numbers and source journal hashes; 170 tasks are still pending. It is not a completed BIRD run.
- The newer claude_bird_r2_partial_176_20261106.json contains176 valid outcomes, P1 33, P2 25 and reward sum30.6, leaving124 tasks pending. Dispatch stopped at the unchanged local budget threshold, not because the account balance was exhausted. Four pending local budget cancellations are separated from upstream transport failures; the latest recovery segment has669 starts/receipts and zero HTTP/usage errors.
- campaign_matrix.json explicitly lists all 18 benchmark/model/repeat units, including those not yet run.
- R2 BIRD recovery retains all valid correct and wrong outcomes; previous infrastructure attempts remain counted.
- Spider project-task successes may reuse supplied inputs, as in the R1 protocol. They are not all new SQL-inference successes.
- Claude Spider R2 and R3 are closed in claude_spider_r2_closed_20261106.json and claude_spider_r3_closed_20261106.json. With the retained R1, correct counts are 18/23/20 out of 67, mean 30.3%, range 26.9%-34.3%. Unscored tasks remain explicitly disclosed.
- R3 includes all-attempt accounting: 729 starts and 729 receipts, four usage-unknown responses, no duplicate or malformed records. Its observed account movement is USD43.70 including failed attempts, not an invoice.
- R3 retains a Provider worker-runtime failure reproduced offline in frozen output_contract.py with sqlglot30.13.0. Product code was not changed mid-campaign. See docs/extraction_provider_projection_incident_20261106.md.
- BIRD Claude R2/R3, and all latest-product GPT/DeepSeek repeats remain pending. Do not compute a final mean by treating missing repeats as zeros.
- Usage-unknown errors and in-flight calls are retained in audit records, not assigned zero cost. Account movement is not a provider invoice.
- No datasets, ground truth, model request payloads or credentials are included here.
