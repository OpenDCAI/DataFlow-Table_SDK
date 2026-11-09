# Extraction research and evaluation helpers

Current local freeze/review navigation: `../docs/extraction_freeze_review.md`.
These research scripts include historical paths and account-specific operations;
they are not all public turnkey launchers. The data-free local freeze tool is
`../scripts/freeze_extraction.py`; it never dispatches evaluation or pushes Git.

These are opt-in development tools, not production defaults. The stable release
entry is `../docs/extraction_release_20261101.md`; historical hypothesis tests
and negative results are preserved for audit, not all recommended for use.

Current paths:

- `run_claude_our_formal.py`: frozen Our-only BIRD-Interact / Spider campaign.
- `resume_spider_formal.py`: Spider-only continuation; retain every valid result,
  including incorrect outcomes, and do not repeat resource/scorer blocks.
- `audit_claude_our_formal.py`: local read-only canonical outcomes and accounting.
- `export_extraction_release.py`: allowlisted data-free release export; no calls.
- `watch_claude_our_formal.ps1`: local progress and shared account snapshots.
- `spider33/run_ordering_queue.py`: project worklist/calculation/ordering adapter.
- `bird_interact/`: official-service adapters and accounted transport.

No script is launched automatically. Live runs require separately restored
datasets/reference resources, private provider configuration, and benchmark
services. BIRD also requires PostgreSQL/WSL and the official simulator source.
The source checks enforce snapshots, budgets and new output directories. Old
diagnostic scripts may deliberately reference ignored historical run folders;
they are retained as research records rather than turnkey entry points.

The current campaign's shared observed-budget threshold is not a provider hard
spending cap. Simulator requests and failed/unknown responses are recorded;
unknown token counts must not be replaced with zero billable consumption.

Offline release checks (no model evaluation):

```powershell
$env:PYTHONPATH='src;packages/tableflow-bench/src;packages/tableflow-bench/extraction/src;experiments;experiments/spider33'
.\.venv\Scripts\python.exe -m pytest packages/tableflow-bench/extraction/tests -q
```

Do not commit `config.local.py`, raw runs, request snapshots, databases or GT.
