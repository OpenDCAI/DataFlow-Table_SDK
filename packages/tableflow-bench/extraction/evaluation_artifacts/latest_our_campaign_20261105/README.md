# Latest Our campaign: Claude closed, auto-group continuation active

The overall three-model campaign is incomplete. All six Claude benchmark/repeat units are closed, with Spider unscored tasks explicitly disclosed. The user subsequently confirmed auto routing: GPT R1 is now active and the remaining GPT/DeepSeek repeats are queued, not waiting for manual group switches.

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
- BIRD Claude R2 and R3 are closed in claude_bird_r2_closed_20261106.json and claude_bird_r3_closed_20261106.json. Each has 300 valid outcomes and zero unscored tasks. Together with R1, P1 counts are 87/73/73 and P2 counts are 57/51/47, both out of 300. Three-run means are P1 25.9%, P2 17.2%, average reward 0.2329, and valid-only mean latency 117.93 seconds.
- R3's linked same-repeat audit has 4,659 starts and 4,659 receipts, 11 usage-unknown receipts and no duplicates or malformed records. These linked records include Spider work; they are not a BIRD-only request count. R2 has two previously disclosed unreceipted starts. Unknown/unreceipted usage must not be treated as free.
- At November 6, 17:01 HKT, read-only quota counters show USD207.98754 observed debit since the original R2/R3 campaign opening, and USD346.34710 available. The original cumulative debit was preserved across recharge and the user-approved cap change to USD300; USD20 balance protection remains. R1's separate mixed-benchmark campaign debit was USD67.480858. None of these account movements is a per-benchmark provider invoice.
- The final Claude R3 coordinator closed with exit code zero at 16:40 HKT; its transport guard closed_sweep and exited. No further Claude trial is running. GPT/DeepSeek continuation now uses the explicitly authorized auto group; do not compute unfinished model/repeat means by treating missing repeats as zeros.
- Live auto sequence: runs/latest_our_auto_20261106/progress.json, following its separate bird_result_dir and spider_result_dir after same-repeat recovery. See docs/extraction_auto_model_campaigns_20261106.md for the fixed-product protocol, limited recovery, USD350 per-model campaign cap and USD20 reserve. The Claude cost checkpoint above remains its own historical account window, not a GPT/DeepSeek charge.
- Public three-run readouts: docs/extraction_latest_claude_bird_3run_20261106.md and docs/extraction_latest_claude_spider_3run_20261106.md. Earlier partial files remain immutable audit checkpoints, not competing final results.
- Usage-unknown errors and in-flight calls are retained in audit records, not assigned zero cost. Account movement is not a provider invoice.
- No datasets, ground truth, model request payloads or credentials are included here.
