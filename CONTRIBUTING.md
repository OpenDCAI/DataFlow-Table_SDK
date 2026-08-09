# Contributing to DataFlow Table SDK

Thanks for your interest in contributing.

## Development setup

```bash
git clone https://github.com/OpenDCAI/DataFlow-Table_SDK.git
cd DataFlow-Table_SDK
python -m venv .venv && source .venv/bin/activate
pip install -e .
```

The project uses a `src/` layout; the importable package is `tableflow`
(`src/tableflow/`).

## Project layout

```text
src/tableflow/
├── core/            # shared data loading, profiling, path & config helpers
├── extraction/      # SQL extraction route
├── processing/      # table processing route
├── analysis/        # heterogeneous-data insight route
├── visualization/   # chart rendering route
└── system/          # router agent + stage registry (the unified entry)
```

Benchmark/experiment tooling for each route (dataset runners, offline
scorers, ablation flags) lives in the separate `packages/tableflow-bench`
distribution, one directory per route (`extraction/`, `processing/`,
`analysis/`, `visualization/`, `pipeline/`), not in `src/tableflow/`. If
you're adding benchmark-only code, it belongs there — see
[packages/tableflow-bench](packages/tableflow-bench).

## Running tests

```bash
python examples/smoke_all.py
```

Runs 7 end-to-end checks (three routes + router single/multi-stage + batch).
Requires a real API key and endpoint — set via env vars or a root `config.py`.

Benchmark-side tests live under each route's own `tests/` directory in
`packages/tableflow-bench/<route>/tests`, e.g.
`pytest packages/tableflow-bench/processing/tests`, after installing that
package.

## Adding a new stage

Stages are registered declaratively — no router changes needed:

```python
from tableflow import DataFlowSystem, default_registry, StageSpec

async def my_runner(inputs: dict, context: dict) -> dict:
    # context carries work_dir, model_name, upstream products, and results.
    ...
    return {"success": True}

registry = default_registry()
registry.register(StageSpec(
    name="export",
    description="What this stage does and when the router should call it.",
    runner=my_runner,
    produces="export",
    consumes="insights",   # optional: the upstream product type it expects
))
system = DataFlowSystem(registry=registry)
```

A stage `runner` is an async callable `(inputs, context) -> dict`. Store any
product downstream stages need in `context` (e.g. `context["my_output"] = path`).

## Conventions

- Match the style of the surrounding code.
- Keep `claude_agent_sdk` imports lazy in modules that should import without it.
- Don't commit experiment artifacts; `runs/` and `dataflow_runs/` are
  gitignored. Benchmark datasets are gitignored under each route's
  `packages/tableflow-bench/<route>/data/`.
- Supply API keys through environment variables, never in committed files.
