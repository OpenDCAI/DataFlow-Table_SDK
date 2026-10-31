# Public completion-context diagnostic

## Evidence before model work

The nine fixed62 missing-table failures do not have one shared cause. Historical
records show, for example:

- Shopify002: one successful module edit to an undeclared model name;
  the public schema declares `shopify__discounts`, not `shopify__discount_codes`.
- Asana001: only an intermediate project/task model was written, and the agent
  ended at 17 requests without implementing the public team/user reports.
- Greenhouse001: the application model was written; the job output was not.
  The original run exhausted its shared20 budget.
- App reporting002: all three intended files were written, but missing scored
  relations remain. This is not the same as the agent never creating SQL.
- SAP001: three module writes were unsuccessful, and the shared20 budget ended.

These observations are failure diagnostics, not correctness labels supplied to
generation. In particular, required scorer tables are not used as a task plan.

The existing public-context code can rank model names/descriptions against the
public task using local lexical retrieval. The previous formal configuration
used `prefix` instead. An offline audit compared both modes on the unchanged
fixed62 cohort, without reading reference databases, generating SQL or scoring.

In 19 tasks, retrieved public metadata names a relevant model without a business
implementation whose name does not appear in the prefix content. This is an
input-visibility observation, not evidence that 19 failures can be repaired.
Original file inventory and read tools remain available to both modes. The
existing 12000-character preview content budget is retained; it is not a cap on
the entire project prompt or token consumption. Metadata serialization and the
common original source schema also consume input tokens.

One actual metadata defect was fixed: harness-owned raw source binding SQL must
not be labelled a business model implementation. Real SQL/Python model files
still count. No model is made mandatory merely because its implementation is
absent or its description is lexically relevant. Disabled models are excluded
from retrieval; original files remain accessible, and no reference-name rules
are embedded in product code.

## Bounded validation policy

The diagnostic fixes Shopify002 before generation. It compares `task_relevant`
first and `prefix` second. Both use the same current source runtime, public
input hashes, proposal generation, all-source input mode, initial snapshot
policy, native8192 setting, shared20 actual HTTP requests, zero grace and
180-second request timeout. Runtime/proof hashes and an actual task-loop test
must pass before loading credentials. The local test inspects the real outer
prompt and reaches actual ExtractionEntry with one stubbed SQL response.

The existing small-diagnostic authorization is used: observe USD2 spent then
stop further requests, keep USD50 reserve, no automatic retry or task expansion.
This is not a gateway hard billing cap; in-flight requests may exceed it. Every
start and terminal attempt is journaled, including failures and unknown usage.
Only a complete, closed pair can inform the one-task quality comparison.

The first preparation ended locally before any API request because the proof
comparator used the CLI context option name instead of the actual preflight
`enhanced_context_mode` policy field. Both preflights had passed. Preserve that
directory and use a separate repaired preparation; no paid attempt is repeated.
A regression now compares the actual proof keys and rejects any input-mode
change beyond the declared retrieval axis.

This work does not authorize a new full cohort. Formal fresh validation remains
17 confirmed correct over fixed62; the >=33% target is not verified.

## Evidence

- `runs/spider33_20261025/public_completion_context_audit_r1.json`
- `runs/spider33_20261025/public_context_shopify_pair_r1/` (zero-API preparation failure)
- `runs/spider33_20261025/public_context_shopify_pair_r2/` (independent frozen diagnostic)
- `experiments/spider33/audit_public_completion_context.py`
- `experiments/spider33/run_contract_pair.py --context-shopify-pair`
- `packages/tableflow-bench/extraction/tests/test_context_retrieval.py`

The focused regression run passed 122 tests with one platform skip. The
`git diff --check` run passed apart from existing LF/CRLF warnings.

## Closed real-model diagnostic

The repaired preparation passed both offline preflights and the actual task-loop
test. The paid controller is terminal, `stopped_without_expansion`. The first
arm completed six HTTP200 requests with known usage; its seventh request ended
in a 180-second ReadTimeout. The agent had only read task/schema/intermediate
files, with no module call, SQL write or submission. The second arm was not
started. Thus no paired quality or accuracy conclusion is available, and this
does not demonstrate that lexical retrieval failed or succeeded at SQL solving.
The timeout does not establish whether the gateway, network or upstream caused
the delay. No invalid-token or quota response was observed.

All seven attempts have terminal records and there are no in-flight requests.
Known usage is 220087 input, 371 output and 9547 cached input tokens, excluding
the unknown usage of the timeout. The diagnostic's observed account window is
USD0.170684: USD193.200702 to USD193.030018. The USD0.011536 movement between the
previous diagnostic's final snapshot and this diagnostic's initial snapshot is
unattributed, not silently added to local usage or called credential leakage.
No more paid requests were sent after this stop.

## Subsequent offline interface handoff

Inspection of the saved Shopify candidate showed the wrong name is not the only
defect: its 68-column output pivots metrics into shipping/line-item/total suffixes
and omits several public unsuffixed output fields. Merely renaming that result
would not establish conformance to the public interface; no rename-and-claim
success experiment was run.

Retrieval now optionally carries the complete public declared column-name list,
deduplicated, within the same serialized selected-document budget. If that list
does not fit, the model identity is retained with an explicit omitted flag and
declared count, not a truncated list presented as a full contract. Retrieval
ranking still uses names/descriptions, not scorer columns or output values.

The revised zero-API fixed62 audit verifies every public context file against
the original trial's input lock. Nineteen tasks still expose missing-model
evidence absent from prefix content. Shopify receives all 42 public declared
column names; Asana receives the 10 team and 9 user fields. All stay within the
existing 12000-character preview content budget. There are tradeoffs: Shopify
selects five descriptions rather than six, and one Greenhouse upstream column
list is explicitly omitted. This is not an information superset.

The real task-loop test verifies these public names reach the planner, and its
selected model write reaches actual Entry. This later interface revision has
not been tested with a live model and is not enabled as a new formal default.
Separate evidence: `public_completion_context_with_interfaces_r1.json`.

Cumulative accounting after the closed diagnostic: 3275 starts/3275 terminal,
zero unfinished, 12 historical HTTP errors/unknown usages, known input68322266,
output2686197 and cached input12491411. The historical observed USD63.205850
movement spans multiple days and is not this diagnostic's cost or an audited
per-request invoice. Formal fresh validation stays17/62; no replay or component
output was merged into it.

Final regression after the interface revision: 123 passed, one platform skip
in40.47 seconds. No APIs were used by the regression suite. The current paid
diagnostic is terminal, and no new paid evaluation is running.
