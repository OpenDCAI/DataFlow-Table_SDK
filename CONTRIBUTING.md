# Contributing to DataFlow Table SDK

Thanks for your interest in contributing.

## Development setup

```bash
git clone https://github.com/OpenDCAI/DataFlow-Table_SDK.git
cd DataFlow-Table_SDK
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"   # runtime deps + pytest
```

The project uses a `src/` layout; the importable package is `tableflow`
(`src/tableflow/`).

## Project layout

```text
src/tableflow/
├── core/         # shared data loading, profiling, path & config helpers
├── extraction/   # SQL extraction route
├── processing/   # table processing route (public API + internal/ implementation)
├── analysis/     # heterogeneous-data insight route
├── system/       # router agent + stage registry (the unified entry)
└── pipeline.py   # low-level chained API (manual stage sequencing)
```

## Running tests

```bash
pytest
```

Tests stub out `claude_agent_sdk` (see `tests/conftest.py`), so the pure-logic
layers (registry, adapters, core helpers, batch parallelism) run without the
SDK or any API access. End-to-end agent runs require the real SDK and a
configured endpoint.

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
- Don't commit experiment artifacts; `docs/archive/`, `runs/`, and
  `dataflow_runs/` are gitignored.
- Supply API keys through environment variables, never in committed files.
