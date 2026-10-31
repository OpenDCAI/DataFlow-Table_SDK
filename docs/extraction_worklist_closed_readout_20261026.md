# Extraction worklist validation: closed readout

## Outcome

The public-worklist-first candidate has **18 confirmed correct tasks out of the
fixed 62 (29.0%)**, 50 submitted candidates and 55 valid outcomes. Seven tasks
remain unscored. This is not a fully completed cohort or a demonstrated 33%
result. The baseline has 17 confirmed passes (27.4%), but different unscored
tasks make the raw one-pass difference an incomplete comparison.

On the **52 tasks with valid outcomes in both runs**, the baseline passed 16
and the candidate passed 18. Candidate-only passes: Activity, Greenhouse,
Lever and Shopify002. Baseline-only passes: Tickit001 and Workday001. This is
a small observed net gain, not statistical or causal proof of generalization.
No valid prior wrong answer was replaced and no best-answer union was used.

Of the 18 passes, 11 involved generated SQL, five reused the original provided
database, and two used provided relations without generated SQL. Keep these
mechanisms separate when describing SQL reasoning gains in the paper.

## Quality, efficiency and cost

| Same 52 valid task pairs | Baseline | Worklist candidate |
| --- | ---: | ---: |
| Correct | 16 | 18 |
| Mean task elapsed time | 283.92 s | 391.47 s |
| Total actual model requests | 770 | 601 |

Fewer requests did **not** mean lower latency. These were separate execution
windows; the data do not isolate gateway latency, queueing or local execution.
Do not describe this candidate as a comprehensive speed improvement.

The original authorization window consumed an observed **$20.160588** of
account credit; the final balance receipt showed **$172.043176**. This includes
interrupted work and concurrent diagnostics, not a verified per-request invoice.
The $20 observation threshold stopped work; in-flight/accounting lag produced
the small excess. There were 782 request starts and 780 terminal receipts.
Two old interrupted requests have no terminal receipt, and two terminal HTTP
504 responses have unknown token usage. Missing usage is not zero cost.

The approved recovery made 128 requests, all with terminal known-usage
receipts. Nine of ten eligible recovery tasks started. Four were stopped by
the budget gate; Recharge002 was never retried. No model process remains
running and no new budget or automatic retry has been opened.

## Unscored Tasks

| Tasks | Evidence-backed reason |
| --- | --- |
| AppReporting002, Asana001, Asset001, QuickBooks001 | Local budget gate rejected the next model dispatch. Raw summaries mislabeled these as agent failures; the audited report corrects this without editing raw evidence. |
| Recharge002 | Original model HTTP 504; approved recovery remained queued when the budget stopped dispatch. |
| NBA001 | 1,800-second process safeguard; no cause inferred from duration alone. |
| Divvy001 | Offline official gold self-match did not complete within the allowed scorer window. |

Real model-step exhaustion and materialization failures remain valid failures.
For example, Airbnb exhausted 20 calls and could not materialize its latest
edits; it was not silently rescued with a stale database. AppleStore stopped
after empty action responses carrying `finish_reason=tool_calls`; the retained
text samples do not contain tool arguments, so the precise protocol cause
cannot be reconstructed from those samples alone.

## Next Low-Cost Improvement

Read-only checks on all 55 valid tasks inspected 95 generated-model outputs.
Seven officially wrong tasks violate explicit public requirements: Analytics
Engineering, Flicks, Netflix, Pendo, Provider, Reddit and Synthea. No inspected
officially correct task raised such an alarm. Ten model interfaces and one
relation identity were unverifiable, so this is not exhaustive coverage.

The opt-in public-output-contract adapter already forwards supported declared
non-NULL and unique constraints through the ordinary ExtractionEntry API.
Passing outputs need no extra judge or planner call; violations feed the normal
repair path within the same 20-call allowance. It does not infer constraints
from column names or repair data by arbitrary filtering, DISTINCT or filling.
It is **not enabled in this paid run**. Seven alarms are not seven rescues;
SQL/Python NaN and collation semantics still need validation before adoption.

Cross-benchmark evidence remains bounded: saved lightweight SQL replay retains
52/60 with no observed regression, but is not fresh model evaluation. Historical
BIRD replay identifies and fixes real binding-scope false positives and adds
typed execution feedback; it does not establish a new BIRD correctness score.
Neither these replays nor the output-contract unit tests prove generalization.

## Reproducible Evidence

- `runs/spider33_20261026/worklist_closed_audited_r1.json`: task identities,
  immutable summary hashes, exact exclusions, paired comparison and final cost.
- `runs/spider33_20261026/public_output_constraint_closed_audit_r1.json`:
  read-only public-declaration observations; zero model calls.
- `runs/spider33_20261026/worklist_infra_recovery_r1/`: original authorization,
  runtime archive, raw ledgers, stop receipt and final accounting.
- `experiments/spider33/finalize_worklist_recovery.py`: offline reconciliation;
  does not edit raw results or issue API requests.
