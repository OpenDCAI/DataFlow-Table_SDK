# Frozen-product projection failure, November 6

The Spider R3 Provider transport recovery exited with a local Python exception.
This is not an authentication, balance or upstream HTTP error. The retry was already
consumed; the task must not be silently retried until it happens to pass.

Observed stack:

- `worklist_calculation_context.py`: `_augment_model_context`.
- Frozen product `core/context_retrieval.py`: `rank_calculation_definitions`.
- Frozen product `core/output_contract.py`: `declared_projection_columns`.
- The set-operation branch reads `scope.set_operation_scopes`.
- The installed `sqlglot==30.13.0` exposes `Scope.union_scopes`, not that attribute.
- The uncaught `AttributeError` terminates the worker before its final summary.

An offline call to the frozen function with the synthetic, non-benchmark SQL
`SELECT 1 AS x UNION ALL SELECT 2 AS x` reproduces the same AttributeError without
any model request. Thus a real product/runtime compatibility defect is confirmed;
changing gateways would not repair it.

The frozen product and dependencies are not modified during this formal campaign.
The event is preserved as a worker runtime failure, not attributed to model quality
or called an infrastructure-only quota failure. It contributes no correct task to
the fixed 67-task denominator. Its started requests and receipts remain in all-attempt
accounting; unknown usage must not be reported as free.

A future product revision should use the actual set-operation scope API with an
explicit conservative fallback and tests for UNION/INTERSECT/EXCEPT, CTE wildcards,
unequal projection widths and BY NAME semantics. That would be a separate version
and require its own validation, not a hidden mid-run patch.
