# Join And Computation Evidence Improvements

Full-run follow-up: the fresh 60-task run finished at 36/60, versus 39/60
for the historical improved control (three gains, six losses). The selected
smoke improvement did not establish an overall accuracy gain. See
`extraction_evidence_full_results_20261018.md` for complete metrics,
accounting, changed cases and comparison limitations. Both runs use adaptive.

## Implemented

The shared evidence layer now addresses two problems from the October 18
case audit. The default remains adaptive; the experimental routed policy is
not promoted. No benchmark IDs, dirty mappings, reference SQL or reference
rows were added to runtime code.

- Multiplicative JOIN evidence is penalized even for ordinary category
  columns, not only key-looking names. The penalty uses observed fanout and
  is weaker on partial samples. A non-key dimension with a unique category
  remains supported; legitimate many-to-many candidates are not prohibited.
- Near-tied alternative key pairs are marked ambiguous instead of silently
  implying one reliable winner. Datasource plans with these alternatives
  no longer report low join-path risk solely on overlap evidence.
- Compact JOIN packets now retain left/right fanout and ambiguity flags.
- Complex-question semantic packets include up to three explicit numeric
  filter/aggregate concepts, each with up to three advisory column candidates.
  Output columns remain separately represented. The role collector reuses
  the existing per-source column scan without an additional datasource load.
- Explicit ID names, observed numeric convertibility, sample distinctness
  and lexical matches remain heuristics. Opaque kN names are not automatically
  treated as identity columns. All-null columns are not invented as known
  numeric measures, and weak or close candidates are marked ambiguous.
- Room count and bedroom count are no longer synonym-equivalent evidence.
- Fast generation is asked to map filter/aggregate concepts as well as
  output aliases, and to consider key roles/fanout rather than category
  overlap alone. Redundant predicate candidate rows are reduced when the
  numeric filter already has a role packet.

These changes do not automatically rewrite SQL, force a highest-scoring key,
or trigger more model requests. The single fast attempt, 1,200 output limit
and existing evidence_v2 repair budgets are unchanged. English calculation
phrase recognition is deliberately limited; it is not general language
understanding. Total_Points and quoted words such as "average rating" are
not automatically interpreted as aggregation instructions. Numeric values
alone cannot establish a measurement's meaning or authoritative source.

## Verification

Offline replay covered the complete saved 60-task improved-control run.
All 58 historically executable queries still execute and all 58 original
answer-match outcomes remain unchanged. Fifty-seven have the same row
multiset. Two differ only in row ordering; one existing wrong GROUP BY /
ORDER BY COUNT / LIMIT 1 query picks a different tied decoy part. It lacks
a unique tiebreaker; the outcome is still wrong in both replays. No runtime
SQL rewrite was applied.

The average reconstructed initial message is 6,304.35 characters versus the
prior recorded 6,154.60 (+2.4%). Mean local planning is 0.106 seconds on this
small cohort, excluding schema initialization and HTTP time. Character size
is not billed token usage and this is not a production-scale latency claim.

Synthetic offline regressions cover category fanout, permitted many-to-many
joins, unique category dimensions, key ambiguity, measure-vs-ID evidence,
null/date values, literals, field-name/operation ambiguity, source-scan reuse,
room/bedroom distinctions and one-call fast-path behavior.

- Specialized extraction checks: 126 passed.
- Complete suite: 308 passed, with the same nine known BIRD protocol failures.
- No new failing tests were observed.

## Fixed Eight-Task Smoke

The subset was fixed before calling the model: six previously identified
problem tasks plus two controls. It uses claude-sonnet-5, four workers and
the default adaptive path. Existing October 17 control results are the
historical comparison, not a fresh randomized concurrent control.

| Task | Historical improved control | Current check |
| --- | --- | --- |
| Apartment l2 | Wrong | Wrong; facility output fixed, bedroom predicate still wrong |
| Rating l2 | Wrong | Correct; uses rating k2 instead of reviewer/review IDs |
| Entrepreneur l2 | Wrong | Wrong; entity primary key still confused with people FK |
| Club/player l3 | Wrong | Wrong; selects Player_ID instead of club FK |
| Workshop l3 | Wrong | Wrong; selects decoy source/workshop key |
| Engineer/skills l3 | Wrong | Correct; engineer FK and normalized ID relation used |
| Engineer/skills l0 control | Correct | Correct |
| Flight l1 control | Correct | Correct |

The selected historical subset has 2/8 matches; the new check has 4/8, with
two gains and no losses. **This is not a new 60-task score or a general
accuracy estimate.** The sample was deliberately chosen from known failures,
and historical/provider variability remains. No best-of union with the old
full run was created and no failed smoke task was retried.

All eight tasks finish on the fast path: eight requests, no errors, no
missing usage and no unfinished attempts. Mean task latency is 9.36 seconds.
All eight responses report finish_reason=stop. Provider usage: 75,949 input
tokens including 40,986 cached, and 1,925 output tokens. Dollar cost remains
unknown without verified gateway pricing/billing semantics, not zero.

Remaining failures show why better evidence alone is insufficient: apartment
filter candidates remain genuinely ambiguous, entrepreneur keys have equal
observed overlap, and the model can still choose a wrong but executable
relation or a clean-looking decoy. No global budget increase or repeated
tuning on the same sample was used to hide these limitations. A fresh full
and previously unused-case evaluation was needed before claiming a
general gain; the subsequent complete development run did not show one.

## Artifacts

All new evidence is under `runs/extraction_evidence_roles_20261018/`:

- `before_source.zip`: pre-change runtime source backup.
- `measured_source.zip`: tested runtime source.
- `offline_replay.json`: all 60 planning reconstructions and 58 SQL replays.
- `smoke_tasks.json`: fixed diagnostic task subset.
- `smoke/`: eight records, product outputs, source hashes, request-start and
  completion ledgers, and usage summary.
- `regression.xml`: full regression receipt.

Original run records and scores were not overwritten. No commit or remote
push was made. No paid full run is left in the background.
