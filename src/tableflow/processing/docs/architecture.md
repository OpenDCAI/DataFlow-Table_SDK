# Processing SDK-CC Architecture

## Goal

The package exposes the multi-agent Claude Agent SDK processing route as a clear
framework, not as a pile of benchmark patches. It keeps the current successful
execution flow intact while making every stage explicit and replaceable.

## Layers

| Layer | Responsibility | Implementation Delegates To |
| --- | --- | --- |
| Entry | Stable public API for callers | `processing_sdk_cc.internal.entry` |
| Agents | Main orchestrator and specialist subagents | `runtime.orchestrator`, `runtime.subagents` |
| Prompts | Route instructions and bounded repair policy | `runtime.prompts` |
| Tools | Public MCP tools for tables/workbooks | `runtime.tools` |
| Sandbox | Execute generated Python in a stable environment | `runtime.sandbox_runner` |
| Hygiene | Deterministic sanitizer before execution | `runtime.code_hygiene` |
| Memory | Lessons, replay, and recurring failure patterns | `runtime.experience_replay`, `runtime.lesson_registry` |
| Finalizers | CSV/workbook artifact normalization | `runtime.csv_public_finalizer`, `runtime.workbook_public_finalizer` |
| Runtime | End-to-end orchestration and artifact logging | `runtime.standalone_runner` |
| Bench | Smoke/evaluation wrappers | `processing_sdk_cc.internal.bench` |

## Preserved Control Flow

1. Build a compact public profile from input files.
2. Search reusable lessons or public-fingerprint script replay.
3. If replay is not used, call the Claude SDK orchestrator.
4. Save generated code as `solution.py`.
5. Run the deterministic hygiene pass into `solution.hygiene.py`.
6. Execute the script in the stable Python sandbox.
7. Finalize CSV and workbook artifacts using public rules.
8. If allowed, perform one bounded repair from public execution evidence.
9. Write transcript, summary, hashes, and artifact paths.

## Boundaries

- Runtime does not need benchmark evaluator or gold values.
- Benchmark scoring belongs in bench/reporting code after artifacts exist.
- Replay and memory are public-pattern mechanisms, not task-id fallbacks.
- The facade is allowed to reorganize names, but not to silently change route
  behavior.

## Refactor Path

Future cleanup should replace delegate modules gradually:

1. Move prompts into `processing_sdk_cc/prompts`.
2. Split memory into small lesson selection, risk tagging, and replay modules.
3. Split finalizers by semantic rule family.
4. Keep the same entry API and preservation tests while replacing internals.
