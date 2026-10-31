# Extraction development workspace

## Current Review Snapshot

The current stable implementation and evidence freeze is packaged on
`dev/extraction-release-20261101`. Start with
`docs/extraction_release_20261101.md` for explicit configuration, benchmark
boundaries, the latest results, and the paper-section review. The reusable SDK
constructor is in `examples/extraction_stable_profile.py`; experimental adaptive
repair is not the selected default. No credentials or datasets are included.

The original 52/60 development snapshot remains available unchanged on
`dev/extraction52-review-20261021`, with its own result and limitations in
`docs/extraction52_review.md`. The restoration notes below are historical context.

Restored on 2026-10-15 for the paper-oriented extraction work.

- Workspace: `D:\projects\Dataflow-Table\DataFlow-Table_SDK-extraction-dev`
- Branch: `dev/extraction-paper-20261015`
- Product baseline: remote `archive/claude-final-results-20261008`, commit
  `4188f1fa363fa3dfd8a6365337a1c4e8588a227a`.
- HDRBench runner: restored from `d2929c7:src/tableflow/extraction/bench/run_hdrbench.py`
  into `tableflow_bench.extraction.hdrbench`; imports the current product agents.
  The added `--preflight-only` mode makes no model requests.
- The existing SDK directory and its uncommitted changes were left intact.

## Environment

Python 3.12.12, isolated `.venv`, editable product SDK and benchmark package.
Dependencies are pinned in `requirements-extraction-dev.lock`. MCP is constrained
to 1.x because the historical adapters use `mcp.server.fastmcp`.

From this repository root:

```powershell
.\scripts\setup_extraction_dev.ps1
.\scripts\check_extraction_dev.ps1
```

The second command is offline. It runs real local SQL and SDK code while mocking
model responses. Its pass count is an integration check, not model accuracy.
The installed Claude Agent SDK includes its own working CLI; it does not need
the old global Claude/Codex wrappers or a running Docker service for these tests.

## Original lightweight benchmark

Three original variant-A cases have been materialized under
`packages/tableflow-bench/extraction/data/hdrbench_smoke` (365,674 bytes).
Each retains l0/l1/l2/l3, public task instructions, and scorer-only gold files.
Private manifests and oracle/trimmed outputs are not copied. The dataset and
runtime outputs are ignored by Git.

Validate all 12 case/level combinations without API calls:

```powershell
.\.venv\Scripts\python.exe -m tableflow_bench.extraction.hdrbench `
  --preflight-only `
  --bench-root packages/tableflow-bench/extraction/data/hdrbench_smoke `
  --limit 3 --levels l0,l1,l2,l3 `
  --results-root runs --run-name hdrbench_preflight
```

Recreate these samples from the surviving original HDRBench tree:

```powershell
.\.venv\Scripts\python.exe packages/tableflow-bench/extraction/scripts/prepare_hdrbench_smoke.py `
  --source D:\projects\Dataflow-Table\Dataflow-Table\hdrbench_full150_v1 `
  --output packages/tableflow-bench/extraction/data/hdrbench_smoke --limit 3
```

The old HDRBench result comparator is retained for development continuity. It
normalizes string case and compares row multisets; it is not a new official
BIRD/Spider result or a final paper scoring specification.

## Live model checks

No live model requests were made during restoration. The archived tracked
`config.py` contained old credentials despite its template description; its
defaults are now empty in this workspace. Revoke/rotate the historical key.
Current credentials and model access still need to be confirmed before a live
run. Store private configuration in the ignored `config.local.py` or environment
variables, not in tracked Python files or command arguments.

For an Anthropic-compatible gateway, configure `DF_API_URL`, `DF_API_KEY`,
`DF_MODEL`, and `DF_API_PROTOCOL=anthropic` in the current shell. A small live
entry point is then:

```powershell
.\.venv\Scripts\python.exe -m tableflow_bench.extraction.hdrbench `
  --bench-root packages/tableflow-bench/extraction/data/hdrbench_smoke `
  --backend claude --model $env:DF_MODEL --limit 1 --levels l0 `
  --max-turns 7 --case-timeout 120 `
  --results-root runs --run-name live_smoke
```

`--backend openai` and `--backend hybrid` remain available for the earlier
development comparisons. They additionally require `OPENAI_API_BASE` and
`OPENAI_API_KEY`; a Claude SDK repair route must have a compatible Messages
endpoint or a tested local protocol bridge. These are opt-in live runs.

## Validation and known baseline issues

After restoration, the authorized live baseline and general-product comparison
were completed. See `docs/extraction_baseline_20261015.md` and
`docs/extraction_generalization_20261015.md` for results and raw evidence paths.
Current offline checks pass 65 lightweight/generalization/accounting tests.
The full suite has 247 passes and nine pre-existing BIRD-specific failures; the shared decoder
also fixed one of the ten original failures described below. The original
baseline was retained without changing its results.

The subsequent adaptive-evidence and contract revision is documented in
`docs/extraction_latency_and_policy_20261015.md`. Its live check was stopped
after repeated request timeouts; it is not a validated replacement for the
complete v1 quality result. No model evaluation from that check remains running.

- Nine lightweight offline integration tests passed.
- Original HDRBench resource/schema preflight: 12/12 passed; zero model calls.
- Dependency consistency passed; bundled Claude CLI runs (`2.1.300`).
- The unchanged archived regression suite had 181 passes and 10 failures.
  All ten failures are in `test_bird_interact.py`: first-JSON parsing, SSE and
  non-JSON gateway response handling, JSON-mode instructions, provider-error
  retry/backoff, and repeated planning context. This is an archived
  source/test mismatch in `interactive_sql_agent.py`, not a missing dataset or
  dependency. It has not been hidden with test skips or fixed by changing the
  product baseline during environment restoration.

Run that diagnostic suite with:

```powershell
.\scripts\check_extraction_dev.ps1 -AllArchivedTests
```

Sparse checkout excludes previous formal results and benchmark data. No BIRD
PostgreSQL database, Spider2 dataset, copied DBT workspace, evaluation queue,
or watchdog was restored or started. Archived results remain on the remote
branch and can be recovered separately when needed.
