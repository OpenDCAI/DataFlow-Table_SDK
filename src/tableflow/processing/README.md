# Processing

Processing solves table tasks in a persistent workspace. The caller supplies
instructions, input files and an output artifact contract. One model owns
investigation, editing and submission; execution success never submits a file.

## Installation and API

Use Python 3.11+ and install `pip install -e ".[processing]"` from the SDK root
in a clean environment. The SDK bundles its MIT-licensed SWE-agent runtime and
declares its dependencies; do not install another `sweagent` into the same
namespace. For desktop Excel also install `pip install -e ".[native]"`. Python file processing
does not require Microsoft Excel. Native Excel objects and calculation require
a compatible, logged-in Windows host with Microsoft Excel installed.

```python
from pathlib import Path
from tableflow.processing import (
    ProcessingClaudeSDKConfig, ProcessingClaudeSDKEntry, ProcessingTask,
    OutputArtifactContract,
)

config = ProcessingClaudeSDKConfig(
    model_name="YOUR_MODEL",
    api_key="YOUR_KEY",
    base_url="YOUR_ENDPOINT",
    swe_provider_protocol="openai_responses",
    chat_reasoning_effort="medium",
    swe_allow_paid=True,
    swe_budget_ledger=Path("run/credits.sqlite"),
    swe_max_total_credits=10,
    # input, output, cache-read, cache-write credits per million tokens:
    swe_credit_rates=(1.2, 7.2, 0.12, 1.5),
)
task = ProcessingTask(
    "Apply the requested workbook changes.", [Path("book.xlsx")],
    Path("delivered"),
    output_artifact_contract=OutputArtifactContract("workbook", ("result.xlsx",)),
)
result = ProcessingClaudeSDKEntry(config).run_task(task)
```

`ProcessingClaudeSDKEntry(config)` accepts an optional explicit configuration;
omitting it loads operator settings from the server environment. The existing
`DataFlowSystem()` and Web entry points need no additional arguments. For paid
routed tasks, set these settings before starting the server:

```text
DF_PROCESSING_ALLOW_PAID=1
DF_PROCESSING_SWE_PROVIDER_PROTOCOL=anthropic_messages
DF_PROCESSING_BUDGET_LEDGER=/absolute/private/path/credits.sqlite
DF_PROCESSING_MAX_TOTAL_CREDITS=10
DF_PROCESSING_SDK_RUN_ROOT=/absolute/private/path/processing-runs
```

Credentials/model use the shared DataFlow configuration (`DF_API_KEY`,
`DF_API_URL`, `DF_MODEL`). Messages is the default workspace transport; select
`openai_chat` or `openai_responses` explicitly for those endpoints. The shared
ledger cap is cumulative across tasks, not a fresh allowance for each request.
Constructor settings take precedence over environment defaults. Paid execution
remains disabled without operator opt-in and a valid ledger/cap; task inputs
cannot authorize spending or override server configuration.

Only explicit, clean submissions are copied into
`task.output_dir/output/<run-id>/`. The returned `selected_artifacts` and
`selected_output_dir` point there, matching Web discovery and downstream stages.
The controller's sealed snapshots, candidates and logs remain private; keep the
run root outside the Web session/delivery tree. Publication is atomic and never
overwrites an existing different delivery. Calculation and model tools are
unchanged by this host-side delivery step.

The provider protocol is explicit: `openai_chat`, `openai_responses` or
`anthropic_messages`. Configure reasoning only if the provider supports it.
Rates are caller-supplied accounting parameters, not a provider price guarantee.
The public class names are stable. `processing_controller="standalone"` selects
the separate script-controller API; its prompts and tools are never combined
with the default workspace controller.

## Workspace and tools

Inputs are staged in `input/`. Files in `work/` and `output/` persist between
calls; Python variables and shell state do not. The workspace is not an OS
security boundary on a trusted host. Container isolation, when available, is
reported explicitly in capabilities.

- `run_python`: read, compute or edit with ordinary Python; optionally read
  requested cells from the saved output without rerunning the script.
- `shell`: noninteractive commands in the advertised shell dialect.
- `table_native`: batch cell/structure/format/object operations. Ordinary reads
  can use saved values; live object state and calculation use owned Excel.
- `table_observe`: continue a saved long-output cursor.
- `table_help`: on-demand native contracts and environment information.
- `submit`: validate and deliver existing files without executing again.

The model may inspect, edit, read results and revise in any useful order. Only
an accepted explicit `submit` delivers artifacts. Files remain editable until
submission; sealed candidate snapshots are immutable. Neither a formula graph
nor successful calculation proves business correctness. Original inputs,
cleanup and output contracts are validated independently.

## Precise-query switch

Precise queries are **off by default**. One setting controls the initial prompt,
tool schema, on-demand help and runtime admission:

```python
ProcessingClaudeSDKConfig(swe_precise_queries=True)  # enable
ProcessingClaudeSDKConfig(swe_precise_queries=False) # disable
```

Alternatively set `DF_PROCESSING_PRECISE_QUERIES=1` (or `0`) before constructing
the config. An explicit constructor value takes precedence. Do not switch the
surface halfway through a conversation.

When disabled, fresh precise queries, `run_python.observe`, native `read_facts`
and `observe`, and query help are not advertised or admitted. Ordinary Python,
native `read`/`sheets`, output readback and long-output continuation remain
available. The Python workbook facade remains a library API, not a globally
disabled capability.

When enabled, `table_observe` accepts **either** `requests` **or** a `cursor`;
query items identify an explicit workspace `path` and a registered `kind`.
`run_python.observe` requests facts from explicit output paths after success.
`table_help(topic="query", name=kind)` supplies exact argument contracts.
Native `read_facts` and `observe` are also advertised using shared contracts.

## Calculation, feedback and recovery

Formula text, saved caches and fresh calculated values are different facts.
Missing or ambiguous caches are reported, never replaced with invented blanks.
Calculation is explicit and publishes only after successful completion. Read
results preserve actual workbook/sheet/coordinate identity, matrix shape,
literal types and continuation markers.

Each task records tool events, provider usage, request/response evidence,
submission identity and timing privately. Unknown provider costs retain their
reservations; they are not reported as confirmed spending. A shared SQLite
ledger bounds concurrent tasks. Network retries preserve the same input and
consume call slots; authentication and invalid payloads are not blindly retried.
`swe_network_attempts=1` disables transient request retries.

Stopped tasks may be resumed with `swe_resume_from` only when cleanup,
checkpoint hashes, task contract, model surface and accounting binding match.
There is no automatic business verdict or implicit submit on interruption.
Original artifacts and scoring copies must remain separate. Benchmark datasets,
scorers and experiment scheduling belong outside this product module.
