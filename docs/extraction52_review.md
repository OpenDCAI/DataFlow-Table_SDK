# Extraction 52/60 Review Snapshot

## What To Review

Branch: `dev/extraction52-review-20261021`.

This branch packages the public ExtractionEntry implementation evaluated on
the unchanged HDRBench 60-task development cohort (15 families, four variants).
The current 39 Python source files match the evaluated frozen snapshot.
The opt-in configuration and reproduction command are in
[the full result report](extraction_goal52_results_20261020.md).

| Metric | Previous complete version | This version |
| --- | ---: | ---: |
| Correct | 46/60 (76.7%) | 52/60 (86.7%) |
| Executable SQLs | 60/60 | 60/60 |
| Mean final-attempt latency | 13.48 s | 14.76 s |
| Mean including all attempts | 15.01 s | 14.76 s |
| API requests | 70 | 63 |
| Input / output tokens | 199,913 / 39,979 | 149,493 / 47,426 |

Eight tasks improve and two regress. Offline replay reproduces all 60 saved
scores and result multisets. Four local SQL edits rescue four answers without
additional model calls; this is not a causal explanation of the entire net gain.
Dollar cost is unknown because a verified gateway tariff is unavailable.

## Implementation

- Format-adaptive, bounded schema/data evidence without an extra routing call.
- Corroborated anonymous-column and relationship-role hypotheses.
- Opt-in single-entity result-grain and descriptive-field rules.
- Execution/result checks and bounded evidence-driven repair.

The evaluated combination does not enable extra semantic planning/review calls.
Heuristic flags remain opt-in, not new global defaults. Source code lives in
`src/tableflow/extraction`; tests and benchmark tooling live under
`packages/tableflow-bench/extraction`.

## Evidence And Limitations

[The compact evidence export](evidence/extraction52_20261020.json) contains paired
task outcomes, accounting, audit summaries and evaluated source hashes. It omits
datasets, prompts, SQL, result rows, reference answers and credentials. Original
local evidence paths in the full report are provenance, not files bundled here.
Re-executing the model evaluation requires separately obtained benchmark data
and authorized credentials. The export alone cannot independently re-score SQL.
Both raw evaluated-byte hashes and LF-normalized hashes are provided because
Git may convert Windows line endings on checkout.

The cohort was repeatedly used for development, with one sequential run per
version. It is not held-out evidence or a guaranteed score. Four remaining
errors have question/reference conflicts; all remain errors in the denominator.
At least one passing all-null output does not establish correct field meaning.

Spider pilots do not yet demonstrate improvement: the latest completed paired
four-task batch submitted three and solved one for each version. An earlier
activity001 pair was correct only for the control. Public-dependency input
adaptation was subsequently corrected, but that revised comparison stopped on
quota exhaustion. These results must not be merged or presented as a formal
Spider accuracy improvement.

## Offline Checks

```powershell
.\scripts\setup_extraction_dev.ps1
.\scripts\check_extraction_dev.ps1
```

These tests use local fixtures and mocked model I/O, not paid model calls.
The snapshot's focused check completed with 305 passing tests (the original
302 plus three tests for the data-free review exporter).
The focused suite is distinct from the archived BIRD protocol tests: the latter
have nine known failures and are not claimed to be fixed by this snapshot.
Spider adaptation experiments, local environments and large evaluation files
are deliberately outside this submission.
