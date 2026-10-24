# scripts/

Bench-level tooling for the tableflow-bench evaluation workspace. These
scripts serve MULTIPLE modules and benchmarks, which is why they live here
instead of inside a single module.

## Data provisioning

- `download_benchmarks.py` — downloads the pinned DABench, T2RBench, and
  VisEval revisions into ignored local data folders (`--all` or per-benchmark).
- `download_plotcraft_data.py` — downloads the bounded PlotCraft runnable
  subset from public Kaggle data.

The DataSpace-Benchmark downloader lives with the evaluation pipeline:
`pipeline/data/download_dataspace.py`.

## Evaluation orchestration

- `run_matrix.py` — resumable 3-agent × 3-model × 4-benchmark module matrix.
- `make_report.py` — aggregates three-trial module summaries into a
  Feishu-ready Markdown report.
- `codex_responses_proxy.py` — benchmark-only Responses→Chat adapter for the
  evaluation Codex process (never changes the SDK or user Codex config).

## Benchmark probes

Single-benchmark diagnostic probes used during module evaluation. They exercise
module SDKs against specific benchmarks and are kept here because each one is
tied to a benchmark release rather than to module functionality:

- `dabench_execution_probe.py`, `dabench_format_probe.py`,
  `dabench_full_probe.py` — DABench release probes.
- `t2r_efficiency_probe.py`, `t2r_recovery_probe.py`,
  `t2r_reliability_probe.py` — T2RBench probes.
- `rescore_analysis.py` — rescores saved analysis generations offline.

## Moved into modules

- `sandbox/` → `analysis/sandbox/` — the Analysis Python Sandbox (Docker
  runtime contract for the analysis module's code-execution backend).
- `check_analysis_sandbox.py` → `analysis/scripts/` — its real-container
  acceptance check (`tableflow.analysis.tools.executor`).
