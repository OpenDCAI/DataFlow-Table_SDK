# Latest Our Extraction: DeepSeek R1

The frozen product is `e1448945df3e7cf77dc806ee43e7e16a5432475e`.
Both fixed cohorts have closed for DeepSeek R1. This is one independent repeat,
not a three-repeat average. R2 has been automatically admitted; R3 remains queued.
Earlier CC/Codex results are historical baselines, not contemporary reruns.

| Benchmark | Fixed tasks | Valid scored outcomes | Official quality | Mean / P50 / P90 latency |
| --- | ---: | ---: | --- | --- |
| BIRD-Interact, a-interact | 300 | 300 | P1 78/300 (26.0%); P2 52/300 (17.3%); average reward 0.234 | 66.05 / 57.62 / 117.81 s |
| Spider2-DBT | 67 | 58 | 47 submitted; 21/67 correct (31.3%) | 314.59 / 339.90 / 514.47 s |

Latency covers valid task attempts, not the wall-clock campaign including all
failed starts, recovery gaps or unscored tasks. Spider has nine explicitly
unscored tasks: four reference preflight failures, three local runtime failures
and two memory-limit failures. The fixed 67-task accuracy denominator includes
them without claiming that they were model-scored. Its correct results comprise
13 modeled-SQL tasks, six provided-input reuse tasks and two provided-relation
reuse tasks. These mechanisms are not all new SQL reasoning successes.

## Frozen Repair-Plan Limit

BIRD recorded 212 valid agent-failure outcomes. Of these, 209 ended in JSON
protocol parsing failure, two exhausted BIRD's action budget before submission,
and one exhausted the model-call allowance. Offline inspection of all 209 final
response snapshots found the same facts: the last request had `max_tokens=500`,
the final finish reason was `length`, and 181 responses had no answer-body text.
Twenty of these tasks had already earned their official P1 pass; those earned
scores remain retained rather than being overwritten by the later failure.

The frozen product requests a short JSON `ExternalRepairPlan` at this point.
The gateway's observed completion-token usage includes reasoning tokens, so a
short response allowance can be exhausted before a usable plan is emitted.
This is an observed system/configuration limitation, not proof of poor SQL
reasoning, a network outage, or a measured counterfactual accuracy gain. The
20-call cap was not the main cause. No output limit, prompt, parser or product
source was changed during the formal campaign. A future limit/fallback change
would require a separately identified configuration, not silent replacement of
valid R1 answers.

The diagnostic exports response hashes, numeric metadata and task identifiers,
not wire content, SQL answers, ground truth or credentials. It makes no new model
calls and changes no score.

## Accounting and Rollover

The BIRD archive's linked segments contain 4,052 starts and 4,052 receipts, with
no duplicate, malformed, unpaired-start or orphan-receipt entries. Five original
failed receipts have unknown token usage and are not treated as free. These
linked counts include the original sibling Spider segment but not every later
Spider-only continuation; they must not be added naively to the Spider archive.

The last BIRD checkpoint reports USD83.365868 of shared DeepSeek campaign debit.
At the next repeat's pre-dispatch snapshot, cumulative debit was USD83.416280.
These are observed account movements for both benchmarks, failed attempts and
delayed billing, not a BIRD-only invoice. All subsequent DeepSeek repeats retain
the same opening usage counter, USD350 model-cycle stop threshold and USD20
balance reserve. GPT's earlier separate paid window remains USD38.264596 and is
not incremented by the intervening DeepSeek work.

The actual R2 controller started both benchmark children after R1's controllers
closed and its ledgers passed. Its frozen product/runtime fingerprints were
checked, the two zero-model official scorer cases passed, and real R2 BIRD
receipts and Spider trial owners were observed. The known Provider Scope error
still drains through the bounded runtime-recovery mechanism; it is disclosed as
a local unscored failure and does not justify changing frozen inference.

## Evidence

- `packages/tableflow-bench/extraction/evaluation_artifacts/latest_our_campaign_20261105/deepseek_bird_r1_closed_20261107.json`
- `packages/tableflow-bench/extraction/evaluation_artifacts/latest_our_campaign_20261105/deepseek_spider_r1_closed_20261106.json`
- `packages/tableflow-bench/extraction/evaluation_artifacts/latest_our_campaign_20261105/deepseek_bird_r1_protocol_limit_diagnostic_20261107.json`
- `experiments/diagnose_bird_protocol_limits.py` (offline reproduction)
