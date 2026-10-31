# Bounded CPU-Overload Recovery: Offline Integration

## Evidence and Motivation

The single infrastructure-recovery pass closed with 155 recorded requests and
155 receipts. Eight requests returned HTTP503 with the explicit provider code
`system_cpu_overloaded`; one connection reset also occurred. All nine affected
tasks remained unscored. Separately, the metadata-repair diagnostic's control
stopped after nine requests on the same CPU-overload error. That diagnostic
cost USD0.072878 in observed account movement and did not start its candidate.

The current strict policy correctly stops bad transport before the next model
call, but a single transient rejection ends an entire multi-call task. This
does not show that all wrong SQL comes from infrastructure. The closed 20/62
score, valid failures and reference comparisons are unchanged.

## Prospective Policy

`experiments/spider33/accounted_cpu_recovery.py` is an opt-in integration layer
above the actual shared20 budget guard and durable request journal. It is not
installed by default or enabled in any paid run yet.

- Only HTTP503 with `error.type=new_api_error` and
  `error.code=system_cpu_overloaded`, no generated choices and no returned usage,
  is eligible. This is not permission to assume the rejected request was free.
- Retry the same frozen JSON payload at most twice, with 30s and 60s backoff.
  Every real dispatch consumes one of the same 20 task slots, including errors.
- Retain every write-ahead start, terminal receipt, unknown usage and payload
  snapshot. Record retry-chain membership using the real journal attempt IDs.
- Only an ID-linked chain ending in a known-usage successful response can mark
  its preceding CPU rejections as recovered. Those receipts remain in costs and
  error totals; they are never filtered out.
- Authentication failures, other HTTP errors, connection exceptions and
  HTTP200 responses without usage do not retry. Exhausted retry allowance or an
  external stop prevents further upstream dispatch.
- Preserve the original local budget-exhausted error when the shared20 budget
  is already used; do not create a fake 21st receipt or reset any allowance.

The benchmark journal now accepts an optional stop-deferral predicate and
attaches the real attempt identity to its response. With no predicate, its
strict-stop behavior remains unchanged. It also records provider error codes.
All previously closed experiments retain their original frozen harness archive;
their runtime locks must not be reused with this later revision.

## Verification and Remaining Gate

The real journal and budget wrappers were tested with a fake provider, not a
mock replacement for the ledger. Verified cases include CPU rejection followed
by success, repeated CPU rejection, different transport failures, equal request
snapshot hashes across retries, the last available budget slot, a completely
exhausted budget, and an external stop arriving during backoff.

The integration, existing bounded-policy primitive and strict-stop regression
suite passed **31 tests**. No paid call was used for these tests.

This is not yet a ready-to-run full benchmark profile. A prospective trial
adapter and its supervisor must explicitly declare the new policy, permit
pending deferred receipts only during a bounded recovery, and verify completed
retry-chain IDs before accepting quality outcomes. Both arms need fresh,
matching offline proofs before another small real comparison. No old manifest,
result, budget or failed attempt is being silently rewritten.
