# DataFlow Table Processing SDK-CC

This is the standalone, cleaned-up multi-agent Claude Agent SDK route for DataFlow
Table processing tasks. It is organized as a small framework-first project:
entry, agents, tools, sandbox, hygiene, memory, finalizers, runtime, and bench
wrappers are separated by responsibility.

The folder is self-contained. It does not need the historical DataFlow-Table
experiment tree to run.

## Layout

```text
processing_sdk_cc_project/
  README.md
  pyproject.toml
  requirements.txt
  configs/
  processing_sdk_cc/
    processing_entry.py      # public task API
    config.py                # model/API/runtime settings
    agents/                  # Claude SDK orchestrator and subagents
    prompts/                 # prompt entry points
    tools/                   # public table/workbook MCP tools
    sandbox/                 # generated-code execution
    hygiene/                 # code sanitizer
    memory/                  # lesson replay and reusable experience
    finalizers/              # CSV/workbook artifact normalizers
    runtime/                 # end-to-end runner
    bench/                   # CLI wrappers
    internal/                # implementation modules used by the framework
    docs/architecture.md
```

`processing_sdk_cc` is the package users import. `processing_sdk_cc/internal`
contains the implementation modules that currently back the route. Keeping the
implementation under `internal` makes the public flow readable while preserving
the existing benchmark-tested behavior.

## Execution Flow

```text
ProcessingTask
  -> compact public profile
  -> lesson/script replay lookup
  -> Claude SDK orchestrator + specialist subagents
  -> solution.py
  -> code hygiene sanitizer
  -> stable Python sandbox
  -> CSV/workbook public finalizers
  -> bounded repair when allowed
  -> transcript.json + run_summary.json + artifacts
```

## Install

```bash
cd processing_sdk_cc_project
pip install -e .
pip install -r requirements.txt
```

## Configure

Use the lab Anthropic-compatible endpoint:

```bash
set DF_API_URL=http://127.0.0.1:18080/v1/messages
set DF_API_KEY=sk-wshwshwshwshwshwshwsh
set DF_PROCESSING_SDK_MODEL=claude-sonnet-4-6-thinking
set DF_PROCESSING_SDK_REPAIR_ROUNDS=1
```

## Run One Task

```bash
python -m processing_sdk_cc.bench.run_task ^
  --task "Read input.csv and write gt.csv with the requested transformation." ^
  --input input.csv ^
  --output-dir runs/example ^
  --model claude-sonnet-4-6-thinking ^
  --base-url http://127.0.0.1:18080/v1/messages ^
  --api-key %DF_API_KEY% ^
  --repair-rounds 1
```

Outputs are written under the selected output directory:

- `run_summary.json`
- `transcript.json`
- `attempts/attempt_*/solution.py`
- `attempts/attempt_*/solution.hygiene.py` when sanitizer patches code
- `attempts/attempt_*/output/gt.csv` or workbook outputs

## Design Notes

- Runtime uses public inputs, public tools, hygiene, sandbox execution, and
  bounded repair.
- Benchmark evaluator/gold should stay outside runtime.
- Lesson replay is organized as reusable experience, not task-id fallback.
- The public package structure is intentionally small so future cleanup can
  replace `internal` modules one layer at a time.
