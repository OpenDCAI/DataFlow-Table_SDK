# Latest Our: Three Models, Two Benchmarks

Status: **checkpoint_with_unresolved_anomalies**, 18/18 closed units. This offline report makes no model calls. Missing rounds are not zeros.

Our uses 20 solver model requests/task. BIRD denominators are300; Spider denominators are67. Unscored tasks stay in the denominator and are disclosed separately. Latency and token columns cover valid results, not all attempts or queue wall time. Cached input is a subset, not additional input.

Historical CLI results are not concurrent reruns. Historical last-noninfra selection, harness/gateway settings and current first-valid selection differ; no causal upgrade effect is inferred. GPT Spider CLI R1 scores are unavailable, not zero. Any independent reconstruction below is not the recovered original R1.

## 1. bird-interact x claude-sonnet-5

Closed independent rounds: 3/3.

| Agent | Run | Quality | Valid / Unscored | Mean latency (s) |
|---|---|---|---|---|
| Latest Our | R1 | P1 87/300 (29.0%); P2 57/300 (19.0%); reward 0.2600 | 300 / 0 | 86.0 |
| Latest Our | R2 | P1 73/300 (24.3%); P2 51/300 (17.0%); reward 0.2213 | 300 / 0 | 156.9 |
| Latest Our | R3 | P1 73/300 (24.3%); P2 47/300 (15.7%); reward 0.2173 | 300 / 0 | 110.9 |
| Historical claude-code | R1 | P1 29/300 (9.7%); P2 19/300 (6.3%); reward 0.0867 | 300 / 0 | 195.6 |
| Historical claude-code | R2 | P1 33/300 (11.0%); P2 24/300 (8.0%); reward 0.1010 | 300 / 0 | 193.1 |
| Historical claude-code | R3 | P1 27/300 (9.0%); P2 17/300 (5.7%); reward 0.0800 | 296 / 4 | 178.9 |
| Historical codex | R1 | P1 41/300 (13.7%); P2 24/300 (8.0%); reward 0.1197 | 300 / 0 | 147.7 |
| Historical codex | R2 | P1 38/300 (12.7%); P2 28/300 (9.3%); reward 0.1167 | 300 / 0 | 218.2 |
| Historical codex | R3 | P1 28/300 (9.3%); P2 17/300 (5.7%); reward 0.0823 | 300 / 0 | 217.8 |

Our mean [min,max] over 3 closed rounds: p1_rate: 25.9% [24.3, 29.0], range 4.7 pp; p2_rate: 17.2% [15.7, 19.0], range 3.3 pp; avg_reward: 0.2329 [0.2173, 0.2600], range 0.0427; mean latency 117.9s [86.0, 156.9], range 70.9s.

Historical claude-code quality mean over 3 scored rounds: P1 9.9%, P2 6.7%.

Historical codex quality mean over 3 scored rounds: P1 11.9%, P2 7.7%.

| Our run | Valid input tokens | Valid output tokens | Cached input subset |
|---|---|---|---|
| R1 | 62,737,828 | 482,810 | 35,973,590 |
| R2 | 84,924,902 | 998,667 | 53,004,939 |
| R3 | 81,488,067 | 1,231,158 | 56,701,893 |

## 2. bird-interact x gpt-5.6-terra

Closed independent rounds: 3/3.

| Agent | Run | Quality | Valid / Unscored | Mean latency (s) |
|---|---|---|---|---|
| Latest Our | R1 | P1 74/300 (24.7%); P2 52/300 (17.3%); reward 0.2247 | 299 / 1 | 85.5 |
| Latest Our | R2 | P1 74/300 (24.7%); P2 49/300 (16.3%); reward 0.2217 | 300 / 0 | 74.0 |
| Latest Our | R3 | P1 75/300 (25.0%); P2 53/300 (17.7%); reward 0.2280 | 300 / 0 | 77.7 |
| Historical claude-code | R1 | P1 43/300 (14.3%); P2 26/300 (8.7%); reward 0.1263 | 300 / 0 | 476.1 |
| Historical claude-code | R2 | P1 38/300 (12.7%); P2 24/300 (8.0%); reward 0.1127 | 300 / 0 | 180.8 |
| Historical claude-code | R3 | P1 31/300 (10.3%); P2 17/300 (5.7%); reward 0.0893 | 300 / 0 | 196.7 |
| Historical codex | R1 | P1 41/300 (13.7%); P2 24/300 (8.0%); reward 0.1197 | 300 / 0 | 282.0 |
| Historical codex | R2 | P1 28/300 (9.3%); P2 17/300 (5.7%); reward 0.0823 | 300 / 0 | 191.4 |
| Historical codex | R3 | P1 40/300 (13.3%); P2 24/300 (8.0%); reward 0.1173 | 300 / 0 | 194.7 |

Our mean [min,max] over 3 closed rounds: p1_rate: 24.8% [24.7, 25.0], range 0.3 pp; p2_rate: 17.1% [16.3, 17.7], range 1.3 pp; avg_reward: 0.2248 [0.2217, 0.2280], range 0.0063; mean latency 79.1s [74.0, 85.5], range 11.5s.

Historical claude-code quality mean over 3 scored rounds: P1 12.4%, P2 7.4%.

Historical codex quality mean over 3 scored rounds: P1 12.1%, P2 7.2%.

| Our run | Valid input tokens | Valid output tokens | Cached input subset |
|---|---|---|---|
| R1 | 87,854,105 | 691,486 | 62,267,679 |
| R2 | 89,146,060 | 692,148 | 63,247,642 |
| R3 | 90,200,669 | 702,557 | 63,696,045 |

## 3. bird-interact x deepseek-v4-flash

Closed independent rounds: 3/3.

| Agent | Run | Quality | Valid / Unscored | Mean latency (s) |
|---|---|---|---|---|
| Latest Our | R1 | P1 87/300 (29.0%); P2 53/300 (17.7%); reward 0.2560 | 300 / 0 | 89.1 |
| Latest Our | R2 | P1 84/300 (28.0%); P2 56/300 (18.7%); reward 0.2520 | 300 / 0 | 84.7 |
| Latest Our | R3 | P1 66/300 (22.0%); P2 49/300 (16.3%); reward 0.2030 | 300 / 0 | 81.9 |
| Historical claude-code | R1 | P1 22/300 (7.3%); P2 14/300 (4.7%); reward 0.0653 | 300 / 0 | 252.6 |
| Historical claude-code | R2 | P1 14/300 (4.7%); P2 14/300 (4.7%); reward 0.0467 | 300 / 0 | 123.5 |
| Historical claude-code | R3 | P1 2/300 (0.7%); P2 2/300 (0.7%); reward 0.0067 | 300 / 0 | 102.9 |
| Historical codex | R1 | P1 31/300 (10.3%); P2 22/300 (7.3%); reward 0.0930 | 300 / 0 | 265.8 |
| Historical codex | R2 | P1 27/300 (9.0%); P2 27/300 (9.0%); reward 0.0900 | 300 / 0 | 171.7 |
| Historical codex | R3 | P1 11/300 (3.7%); P2 11/300 (3.7%); reward 0.0367 | 300 / 0 | 126.0 |

Our mean [min,max] over 3 closed rounds: p1_rate: 26.3% [22.0, 29.0], range 7.0 pp; p2_rate: 17.6% [16.3, 18.7], range 2.3 pp; avg_reward: 0.2370 [0.2030, 0.2560], range 0.0530; mean latency 85.2s [81.9, 89.1], range 7.1s.

Historical claude-code quality mean over 3 scored rounds: P1 4.2%, P2 3.3%.

Historical codex quality mean over 3 scored rounds: P1 7.7%, P2 6.7%.

| Our run | Valid input tokens | Valid output tokens | Cached input subset |
|---|---|---|---|
| R1 | 44,884,274 | 2,378,221 | 40,157,096 |
| R2 | 44,168,781 | 2,288,145 | 38,780,270 |
| R3 | 38,479,309 | 1,888,498 | 33,242,615 |

## 4. spider2-dbt x claude-sonnet-5

Closed independent rounds: 3/3.

| Agent | Run | Quality | Valid / Unscored | Mean latency (s) |
|---|---|---|---|---|
| Latest Our | R1 | 18/67 (26.9%); submitted 56 | 61 / 6 | 386.3 |
| Latest Our | R2 | 23/67 (34.3%); submitted 56 | 60 / 7 | 317.4 |
| Latest Our | R3 | 20/67 (29.9%); submitted 57 | 59 / 8 | 389.1 |
| Historical claude-code | R1 | 8/67 (11.9%); submitted 48 | NR / NR | 289.1 |
| Historical claude-code | R2 | 13/67 (19.4%); submitted 52 | NR / NR | 593.4 |
| Historical claude-code | R3 | 5/67 (7.5%); submitted 50 | NR / NR | 395.4 |
| Historical codex | R1 | 7/67 (10.4%); submitted 43 | NR / NR | 240.6 |
| Historical codex | R2 | 5/67 (7.5%); submitted 36 | NR / NR | 515.9 |
| Historical codex | R3 | 5/67 (7.5%); submitted 32 | NR / NR | 441.5 |

Our mean [min,max] over 3 closed rounds: accuracy: 30.3% [26.9, 34.3], range 7.5 pp; mean latency 364.3s [317.4, 389.1], range 71.7s.

Historical claude-code quality mean over 3 scored rounds: accuracy 12.9%.

Historical codex quality mean over 3 scored rounds: accuracy 8.5%.

| Our run | Valid input tokens | Valid output tokens | Cached input subset |
|---|---|---|---|
| R1 | 46,180,455 | 227,260 | 27,781,597 |
| R2 | 12,422,724 | 202,659 | 2,152,141 |
| R3 | 14,888,967 | 277,182 | 529,757 |

| Our run | Modeled SQL correct | Provided relations correct | Provided input correct |
|---|---|---|---|
| R1 | 11 | 2 | 5 |
| R2 | 15 | 2 | 6 |
| R3 | 12 | 2 | 6 |

## 5. spider2-dbt x gpt-5.6-terra

Closed independent rounds: 3/3.

| Agent | Run | Quality | Valid / Unscored | Mean latency (s) |
|---|---|---|---|---|
| Latest Our | R1 | 20/67 (29.9%); submitted 52 | 55 / 12 | 174.6 |
| Latest Our | R2 | 20/67 (29.9%); submitted 56 | 59 / 8 | 159.8 |
| Latest Our | R3 | 21/67 (31.3%); submitted 56 | 59 / 8 | 160.0 |
| Historical claude-code | R1 | NR (official score unavailable) | 67 / 0 | 332.9 |
| Historical claude-code | R2 | 9/67 (13.4%); submitted 45 | 67 / 0 | 411.1 |
| Historical claude-code | R3 | 9/67 (13.4%); submitted 39 | 66 / 1 | 773.5 |
| Historical codex | R1 | NR (official score unavailable) | 67 / 0 | 262.9 |
| Historical codex | R2 | 12/67 (17.9%); submitted 54 | 67 / 0 | 632.0 |
| Historical codex | R3 | 8/67 (11.9%); submitted 35 | 67 / 0 | 759.6 |
| Independent claude-code | Reconstruction, not original R1 | 14/67 (20.9%); submitted 48 | 63 / 4 | 144.2 |
| Independent codex | Reconstruction, not original R1 | 7/67 (10.4%); submitted 41 | 63 / 4 | 162.7 |

Our mean [min,max] over 3 closed rounds: accuracy: 30.3% [29.9, 31.3], range 1.5 pp; mean latency 164.8s [159.8, 174.6], range 14.8s.

Historical claude-code quality mean over 2 scored rounds: accuracy 13.4%.

Historical codex quality mean over 2 scored rounds: accuracy 14.9%.

| Our run | Valid input tokens | Valid output tokens | Cached input subset |
|---|---|---|---|
| R1 | 14,056,166 | 100,287 | 12,501,471 |
| R2 | 14,787,379 | 114,591 | 12,952,184 |
| R3 | 15,037,001 | 104,977 | 13,337,493 |

| Our run | Modeled SQL correct | Provided relations correct | Provided input correct |
|---|---|---|---|
| R1 | 12 | 2 | 6 |
| R2 | 12 | 2 | 6 |
| R3 | 13 | 2 | 6 |

## 6. spider2-dbt x deepseek-v4-flash

Closed independent rounds: 3/3.

| Agent | Run | Quality | Valid / Unscored | Mean latency (s) |
|---|---|---|---|---|
| Latest Our | R1 | 20/67 (29.9%); submitted 42 | 60 / 7 | 414.8 |
| Latest Our | R2 | 16/67 (23.9%); submitted 42 | 62 / 5 | 414.2 |
| Latest Our | R3 | 17/67 (25.4%); submitted 39 | 61 / 6 | 380.4 |
| Historical claude-code | R1 | 16/67 (23.9%); submitted 57 | NR / NR | NR |
| Historical claude-code | R2 | 16/67 (23.9%); submitted 57 | 67 / 0 | 414.3 |
| Historical claude-code | R3 | 15/67 (22.4%); submitted 54 | 67 / 0 | 376.3 |
| Historical codex | R1 | 8/67 (11.9%); submitted 44 | NR / NR | NR |
| Historical codex | R2 | 10/67 (14.9%); submitted 40 | 67 / 0 | 280.0 |
| Historical codex | R3 | 9/67 (13.4%); submitted 39 | 67 / 0 | 249.8 |

Our mean [min,max] over 3 closed rounds: accuracy: 26.4% [23.9, 29.9], range 6.0 pp; mean latency 403.2s [380.4, 414.8], range 34.3s.

Historical claude-code quality mean over 3 scored rounds: accuracy 23.4%.

Historical codex quality mean over 3 scored rounds: accuracy 13.4%.

| Our run | Valid input tokens | Valid output tokens | Cached input subset |
|---|---|---|---|
| R1 | 10,858,237 | 1,068,673 | 9,223,547 |
| R2 | 10,404,238 | 1,047,695 | 8,838,447 |
| R3 | 9,151,058 | 881,030 | 7,923,161 |

| Our run | Modeled SQL correct | Provided relations correct | Provided input correct |
|---|---|---|---|
| R1 | 12 | 2 | 6 |
| R2 | 8 | 2 | 6 |
| R3 | 9 | 2 | 6 |

## Interpretation And Accounting

Claude/GPT source: `e1448945df3e7cf77dc806ee43e7e16a5432475e`. Repaired DeepSeek source: `3102a594ca8ce755b448aa5add74ed4dbe6c2956`. The latter adds shared output-protocol recovery and SQLGlot compatibility; old DS answers are excluded. Valid failed answers are never resampled. DS R1/R2/R3 admission circuit reviews did not change per-task inference. Resource guards differ across Claude Spider segments; see the closed artifacts.

Spider scores include legal supplied-input/relations reuse and are not pure SQL reasoning scores. Zero-model reuse mechanisms are separated above. No hidden GT is used by the solver.

All-attempt cost evidence is separate from valid-result tokens. Numeric station balance units are not verified cash USD. Do not sum overlapping BIRD/Spider branch account windows; do not treat unknown usage as free. Claude R1 separate mixed-benchmark cycle:67.480858; R2/R3 cycle:207.98754 (the November6 closed checkpoints). No per-benchmark or per-agent invoice is inferred.

This is an amended evidence checkpoint, not goal completion. Original frozen artifacts are unchanged. Claude Spider R2 now has60 valid/56 submitted/23 correct after one zero-model re-score; DS Spider R3 has61 valid/39 submitted/17 correct after the finite infrastructure recovery.

The GPT Spider reconstruction is reported separately from the historical R2/R3 baseline mean; it is not substituted into the missing historical R1 slot. Its Codex automatic-review calls consume the same20 actual-call cap. CLI unchanged starting databases are not auto-submitted, whereas Our separately permits declared provided-input reuse; this limits causal comparison.

At its closing cutoff, the original GPT model-cycle debit is **344.288986 station units**, including failed/superseded work and diagnostics, not a fresh allowance. Older account cutoffs below are historical snapshots and must not be added to this total.

DS BIRD structured-format failures remain21/21/66 tasks across the frozen rounds. Historical DS CLI R3 local timeouts are294/300 (CC) and274/300 (Codex), with shorter decision deadlines than R1. These scores cannot establish capability differences alone. Independent small checks have not established a population-wide remedy.

Four repeated Spider reference-input cases remain externally unscoreable. Other runtime, transport and resource cases are not silently converted to valid wrong answers. Six affected public projects passed zero-inference compatibility/resource preflights; those preflights do not count as correct answers or completed model tasks.

GPT closed model-cycle debit: **313.576914**; 12269 paired starts/receipts, 39 usage-unknown receipts. Source: `gpt_3run_closed_summary_20261107.json`.

DS R1 fresh-repeat debit: **35.038570**; original model-cycle debit **131.795154** at `2026-11-07T13:02:44.670954+00:00`. All-attempt joint union: 5482 starts / 5482 receipts, 5 usage-unknown receipts. Source: `deepseek_repaired_r1_closed_summary_20261107.json`.

DS R2 fresh-repeat debit: **38.084738**; original model-cycle debit **169.879892** at `2026-11-07T15:39:25.091171+00:00`. All-attempt joint union: 5505 starts / 5505 receipts, 6 usage-unknown receipts. Source: `deepseek_repaired_r2_closed_summary_20261107.json`.

DS R3 fresh-repeat debit: **31.907876**; original model-cycle debit **201.787768** at `2026-11-08T02:19:45.620127+00:00`. All-attempt joint union: 4932 starts / 4932 receipts, 19 usage-unknown receipts. Source: `deepseek_repaired_r3_closed_summary_20261107.json`.

Every latest-Our row has its exact source filename and SHA256 in the companion JSON. LF-normalized source hashes also support Git/Linux verification; historical creation-byte references permit only LF/CRLF conversion, not content changes. Historical evidence: `historical_cli_baselines_verified_20261107.json` (56 verified Git blobs).
