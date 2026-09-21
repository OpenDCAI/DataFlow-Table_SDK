# Analysis Repair Progress

Updated: 2026-09-21. This records implementation status, not promised model gains.

## Completed In This Batch

- Versioned DABench named-answer scoring, order-independent field mapping,
  scalar numeric tolerance, conflict detection, partial answer accuracy,
  and explicit ambiguous-label handling. No numeric mining from prose.
- Generated report body serialization for T2R, excluding echoed questions,
  run metadata and identical paragraphs. Fixed keypoint and newline splitting.
- Explicit SDK outcome classification: structured API status is retryable;
  unproven needs_input, parse errors and empty answers count as failed trials.
- Runtime result subtype/error/API status persisted in product artifacts.
- Tool content-block normalization and separate failed-tool records. Failed
  calls no longer become verified evidence. The total attempt limit remains.
- Offline rescoring with source and code hashes, per-trial statistics,
  historical scores, source preservation, and zero new API calls.
- Resume rejects mixed scoring/protocol versions before rewriting samples.
- Preserved the previously added historical-sample intersection option.

## Validation

```bash
python -m pytest packages/tableflow-bench/analysis/tests \
  packages/tableflow-bench/visualization/tests -q
git diff --check
```

Result: 71 tests passed; whitespace checks passed.

Offline execution:

```bash
python packages/tableflow-bench/scripts/rescore_analysis.py \
  --runs runs/formal-20260829 \
  --output runs/analysis-rescore-v2-20260921-final
```

All 18 Analysis jobs / 15,039 saved trials processed. Source results and
samples verified unchanged by SHA256. Pinned DABench task 734 has repeated
answer names without group identifiers; its three trials remain in each
job, with null scores and a disclosed 768-trial scoring denominator.

The offline report is a new measurement of historical generations, not an
online run of the corrected product. Original generation errors remain;
historical fallback text cannot prove whether an API failed.

## Pending, In Order

1. Data loading and dataset state: encoding/sheet discovery, explicit parse
   policy, no silent row loss, state propagation across filter/aggregate calls.
2. A constrained Python executor integrated into the existing Agent SDK/MCP
   loop, with verified runtime isolation rather than unrestricted host Bash.
3. Tool/budget factorial ablation and compact result schema, with a frozen
   evaluation contract and same-time baseline.
4. Provider bridge tracing and targeted backend changes only after a
   reproducible protocol discrepancy has been isolated.

No new paid generation, loader change, code executor or backend replacement
has been run or claimed complete in this batch. Core changes are described
in `SRC_AUDIT.md`; datasets and result artifacts stay out of the code PR.
