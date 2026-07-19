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
| Memory | Principles, skills, lessons, replay, and recurring failure patterns | `runtime.internalized_principles`, `runtime.skill_registry`, `runtime.experience_replay`, `runtime.lesson_bank` |
| Reflection | Failure signature routing and bounded repair scope | `runtime.reflection_router` |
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
8. Build a reflection report from generated code, execution logs, hygiene, and public finalizer reports.
9. If allowed, perform one bounded repair from public execution evidence and the reflection repair scope.
10. Write transcript, summary, hashes, and artifact paths.

## Knowledge Layers

The SDK route now uses three knowledge layers instead of a growing patch file.

| Layer | Purpose | Runtime Form |
| --- | --- | --- |
| Internalized principles | Small universal workflow behavior | Compact prompt context |
| Skills | Reusable table-task methods | Skill registry selected by task/failure family |
| Lessons | Sparse recurring failure experience | YAML lesson bank with evidence and deny gates |

Reflection uses these layers only after observing a failed attempt. It classifies
the failure family, retrieves eligible skills and lessons, then emits a bounded
repair plan. This lets the agent remember prior mistakes without turning every
past failure into a hard-coded Python patch.

## Boundaries

- Runtime does not need benchmark evaluator or gold values.
- Benchmark scoring belongs in bench/reporting code after artifacts exist.
- Replay and memory are public-pattern mechanisms, not task-id fallbacks.
- Reflection reports cannot contain gold, expected values, evaluator diffs, or
  task-id repair branches.
- The facade is allowed to reorganize names, but not to silently change route
  behavior.

## Refactor Path

Future cleanup should replace delegate modules gradually:

1. Move prompts into `processing_sdk_cc/prompts`.
2. Move remaining large prompt text into compact principle/skill/lesson manifests.
3. Split finalizers by semantic rule family.
4. Keep the same entry API and preservation tests while replacing internals.
