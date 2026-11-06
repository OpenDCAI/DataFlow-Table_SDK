# Latest Our: GPT and DeepSeek Spider2-DBT R1

These are first-repeat results, not three-repeat means. The fixed denominator is67
source-available tasks; unscored tasks remain in that denominator without being
misrepresented as officially scored wrong answers. Product commit
`e1448945df3e7cf77dc806ee43e7e16a5432475e`, 20 solver model requests per attempt,
and preassigned8GiB trial-tree protection match the latest Claude configuration.
Valid correct and wrong results were retained; only unscored infrastructure
attempts were eligible for bounded continuation. No SQL answers were unioned
across independent repeats or models.

| Model | Valid | Submitted | Official correct | Correct /67 | Mean / P50 / P90 latency |
| --- | --- | --- | --- | --- | --- |
| GPT-5.6-terra | 55 | 52 | 20 | **29.9%** | 174.60 /146.82 /357.34 s |
| DeepSeek-v4-flash | 58 | 47 | 21 | **31.3%** | 314.59 /339.90 /514.47 s |

Latency covers valid final attempts only, not all retries or whole-queue wall time.
Candidate accuracy is20/52=38.5% for GPT and21/47=44.7% for DeepSeek; it is not
the official full-task accuracy and must not replace the fixed-denominator column.

| Model | Generated SQL route correct | Official input reuse correct | Supplied relations correct |
| --- | --- | --- | --- |
| GPT-5.6-terra | 12 | 6 | 2 |
| DeepSeek-v4-flash | 13 | 6 | 2 |

The overall score is not a pure new-SQL reasoning score. These legal reuse routes
are separately identified rather than described as new model inferences.

## Unscored tasks

Both models have three frozen-product worker runtime failures on Provider,
Quickbooks002 and Quickbooks001, and four reference preflight blocks on Chinook,
Airbnb002, Biketheft and Google Ads. The worker failures are the SQLGlot projection
Scope attribute incompatibility already disclosed for Claude, not an invented
model-quality failure or a product fix applied during measurement.

GPT additionally retains four transport failures (ATP Tour, Shopify002, XeroNew002,
Airbnb001) and one memory-protection exit (NBA), for12 unscored tasks total.
DeepSeek retains memory-protection exits on ATP Tour and NBA, for9 total.

## Accounting and provenance

GPT's linked Spider lineage has933 request starts and933 receipts, including22
usage-unknown receipts. DeepSeek's has1,139 starts and1,139 receipts, including13
usage-unknown receipts. Both have no duplicate, malformed or unreceipted starts.
These counts include the original sibling BIRD segment but not separate later
BIRD continuation branches. Do not add a BIRD lineage's counts without deduplicating
the common original segment. Unknown usage is not zero cost.

GPT's account window ends at the subsequent DeepSeek campaign opening
(November6,19:40:44 HKT), after GPT paid workers drained and before DeepSeek paid
dispatch. Observed debit is **USD38.264596** from the original GPT origin. This
includes the partial BIRD pass, failed attempts and setup, not a Spider-only bill.
DeepSeek's continuing shared campaign showed **USD47.508488** debit and
**USD260.574016** available at the22:40:50 HKT export; its BIRD work was not finished.
That snapshot is not a finalized DeepSeek campaign cost or a provider invoice.

Public evidence is in `packages/tableflow-bench/extraction/evaluation_artifacts/`
`latest_our_campaign_20261105/gpt_spider_r1_closed_20261106.json` and
`deepseek_spider_r1_closed_20261106.json`. The exporter verifies actual trial
summaries, step budgets, memory guards, fixed source fingerprints and the final
merged terminal cohort across closed continuation segments. Old queued entries
are not falsely required to change in immutable earlier segments; every task must
instead be terminal in the latest same-repeat merged state.

GPT BIRD R1 is still partial (46 valid), and both models' R2/R3 remain incomplete.
Historical CLI comparisons must continue to be labeled historical, not contemporary.
