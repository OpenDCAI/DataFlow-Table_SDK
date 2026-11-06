# BIRD Protocol Validation and Formal Hold

The user requested a hold on further formal BIRD dispatch before validating the
repair-plan protocol. Spider continues; no frozen formal product, valid answer,
historical score or paid-attempt journal was overwritten. DeepSeek R2 BIRD is
incomplete: 47 valid outcomes, P1=11, P2=10, reward=10.7, plus four operator-stop
interruptions. Its 643 BIRD requests all have receipts, with no unknown usage or
HTTP errors. The checkpoint is explicitly not a completed 300-task repeat.

## Isolated Change

The frozen agent already falls back to an existing legal repair route after
two invalid internal plans, but exhausted JSON parsing happens before that
validation handler and used to abort the task. The isolated candidate attaches
both completions' usage to a typed protocol error and catches it only inside
internal repair planning. It then uses the existing legal route without another
planning model call, leaving the model to produce and submit any SQL.

The fallback does not generate SQL or mark it correct. It does not catch HTTP,
authentication, unknown-usage or model-call-budget failures. Malformed action
outputs still fail rather than being turned into fabricated tool calls. The
500-token plan and 4000-token action caps initially remain unchanged. A separate
candidate-only variant raises only the internal plan cap to4000. Neither variant
is installed into the product or admitted formal source. Patches and normalized
source hashes make both variants reproducible.

## Selected-Case Results

All attempts used the same selected task, `alien_5`, official services/scorer,
DeepSeek model name and20 solver-call cap. Each independently initializes its
database. Selection followed an observed truncated-plan failure; these are
mechanism diagnostics, not representative benchmark results or new repeats.

| Diagnostic arm | Plan cap | Solver calls | Submitted SQL | P1 / P2 | Task latency | Observation |
| --- | ---: | ---: | ---: | --- | ---: | --- |
| Frozen e144 | 500 | 14 | 1 | 0 / 0 | 111.95 s | Two500-token plan replies ended with `length` and no body; task aborted. |
| Typed protocol fallback | 500 | 14 | 2 | 0 / 0 | 202.55 s | Fallback was actually reached; a second SQL was submitted, but still incorrect. |
| Separate wide-plan candidate | 4000 | 18 | 0 | 0 / 0 | 280.45 s | Terminated on incomplete submission-action JSON despite `stop`; did not establish whether the larger repair-plan allowance helps. |

The first pair validates recovery from an internal protocol failure, not an
accuracy gain. Independent trajectories and observed routing variation also
prevent attributing the latency difference solely to the patch. The wide-plan
attempt is not a repeat of the baseline and is not evidence against a larger
plan allowance: its final failure occurred in the action response, not a
successfully observed repair-planning call.

## Additional Response Evidence

In the wide-plan attempt, calls16-18 requested4000 output tokens, but returned
only125,125 and140 completion tokens. All reported `finish_reason=stop`; their
raw SSE content began with a `submit_sql` action but lacked its closing JSON
string/object delimiters. Saved snapshots were not locally truncated, and the
numeric metadata and hashes are exported without SQL or wire content. This is
different from the original500-token `length` failures. No missing SQL or JSON
tail was fabricated or executed.

The returned model label changed during the earlier pair:23 solver receipts
reported `deepseek-flash` with DeepSeek-style usage fields, while five reported
`deepseek-v4-flash` with another usage shape. All18 solver receipts in the later
attempt used the second label/shape. Every request still asked for
`deepseek-v4-flash`. These observations suggest routing/format variation but do
not prove a change of the actual underlying model or identify who truncated a
response. The teacher was asked to inspect the00:35-00:49 HKT routing window.

One response identifier is `chatcmpl-9ecbd02b-50a0-4a05-bb43-b35b8112f71f`
(2026-11-07 00:48:58 HKT). No `x-request-id` was returned. The other two IDs,
timestamps and response hashes are in the diagnostic artifact.

## Cost and Decision Boundary

Across both nonoverlapping diagnostics,54 requests have54 receipts:46 solver
calls and eight simulator calls. There were no HTTP errors, unknown usage,
unpaired starts or automatic paid retries. Total recorded usage is559,076 input
tokens, including333,331 cached-input tokens, and28,816 output tokens.

The two observed account windows moved USD1.032334 and USD0.852260. Each also
includes overlapping Spider consumption, so their USD1.884594 sum is not a
diagnostic-only invoice and must not be added again to campaign account movement.
All such consumption remains within the original DeepSeek cumulative accounting
origin and itsUSD350 stop / USD20 physical-balance protection.

Formal BIRD remains held. The available evidence supports fixing a genuine
exception-handling gap, but does not yet establish an accuracy improvement or
a validated new formal BIRD configuration. No larger paid sweep or new-model
comparison was launched from these selected-case results.

## Artifacts

- `deepseek_bird_r2_operator_hold_partial_20261107.json`
- `deepseek_bird_protocol_pair_diagnostic_20261107.json`
- `deepseek_bird_protocol_wide_diagnostic_20261107.json`

These files are under
`packages/tableflow-bench/extraction/evaluation_artifacts/latest_our_campaign_20261105`.
Preparation, bounded execution and content-free publication use
`experiments/run_bird_protocol_probe.py`; isolated patches are staged by
`experiments/stage_bird_protocol_candidate.py`. The local full journals and
response snapshots remain outside GitHub.
