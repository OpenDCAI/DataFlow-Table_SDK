# View writeback safety: verified repair and limits

## Failure and generalized repair

The frozen F1 failure contains a model that reads the original
`finishes_by_driver` view and writes a DBT model of the same name. Replacing the
destination view with that SELECT creates a recursive self-reference. This is
a writeback binding defect, not evidence that the model cannot write SQL.

The product's generic `core/view_writeback.py` follows local view dependencies
and expands only paths reaching the destination. The DBT adapter obtains current
view definitions and builtin-function provenance from the local catalog. It
preserves aliases, local CTE scope, duplicate/NULL semantics and live clock
expressions; it does not freeze row values, invent business expressions, call a
model, or weaken the original provided-result snapshot policy. Physical source
names inside expansions are qualified to prevent capture by an outer CTE.

Unsupported cycles, nonlocal or dynamic sources, unresolved search paths,
ambiguous definitions, unsupported functions and expansion-budget overflow are
refused without writing a project file. There are no task-name rules in the
production implementation.

## Paired offline evidence

Both arms use the original public inputs and the same four saved generated SQL
replies. Neither arm regenerates SQL or uses scorer values as an input.

| Experiment | Binding off | Binding on | Actual API requests |
| --- | --- | --- | ---: |
| Patch broken view only | Incorrect | Readable but still incorrect: three outputs absent | 0 |
| Rebuild the same four saved models | Build failed; official 0 | Build succeeded; official 1 | 0 |
| Actual Module -> ExtractionEntry -> harness finalization | Build failed; official 0 | Build succeeded; official 1 | 0 |

The last experiment stubs the four saved model replies, not the Entry or
writeback logic. It is an execution-path regression, not a fresh agent run.
The original replay omitted submission metadata export, so a separate closed
scoring step exported the saved records and scored copies of the candidates.
The original candidates and formal scores remain unchanged.

Scoring policy matters here: the unpinned-thread closed score returned 0 for
both arms; the same closed candidates under the existing formal one-thread
scorer policy returned 0/1. The outputs are views, and tied LIMIT queries can
depend on execution order. Preserve both reports; do not search thread settings
for a passing score or call this evidence an additional formal correct task.
The authoritative binding fix is demonstrated by successful, readable DBT
outputs; its task-level score claim is conditional on the frozen scorer policy.

## Fresh probe and accounting

One fresh F1 diagnostic used the common shared20 HTTP budget, no grace or retry,
USD1 observed spend stop, USD50 reserve and a 180-second request timeout. The
first request ended in ReadTimeout after approximately 180 seconds. The
controller stopped without expansion: one start, one terminal record, zero
module calls and zero submissions. There was no quota/invalid-token response.
The timeout alone cannot locate the fault in the gateway, upstream or network.

Usage was unknown. Observed account movement in its observation window was zero,
but this does not establish zero tokens or zero final charge. Last observed
balance was USD193.212238 at 2026-10-25 13:47:58 Hong Kong time. Cumulative
accounting then had 3268 starts/3268 terminal, zero unfinished and 11 historical
HTTP errors/unknown usages; those totals are not this probe's consumption.

Formal fresh validation remains 17 confirmed correct over fixed62, with three
original transport-unknown outcomes. No offline success is merged into it.
The >=33% goal is not verified.

## Evidence

- `runs/spider33_20261025/view_writeback_replay_r1/`
- `runs/spider33_20261025/view_writeback_build_r1/report.json`
- `runs/spider33_20261025/view_writeback_entry_replay_r1/report.json`
- `runs/spider33_20261025/view_writeback_entry_closed_score_r1/report.json`
- `runs/spider33_20261025/view_writeback_entry_closed_score_single_thread_r1/report.json`
- `runs/spider33_20261025/view_writeback_fresh_f1_r1/paid_execution/report.json`
