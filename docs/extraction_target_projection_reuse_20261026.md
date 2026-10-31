# Target-Shaped Projection Reuse: Diagnostic Observation

An offline scan of all 156 captured module calls in the closed fixed62 report
found five later direct-projection reuses across two tasks: four in Synthea,
one in SAP. Both tasks have valid officially incorrect outcomes. Selection is
based on SQL shape and recorded aliases, not whether an outcome was correct.

The pattern requires a previous successful invocation for the same model,
a later SELECT containing only columns/aliases/stars from a target-shaped
physical alias, and that alias being absent from the task's first captured
source bridge. Four of five events also have changed actual request hashes.
Filters, aggregates, casts, multiple relations, CTEs, limits, DISTINCT and
wildcard EXCLUDE/REPLACE are conservatively excluded. Seventeen parser tests
pass. No model, scoring, quota or data-changing operation was performed.

This is not proof of identical result data or that reuse is intrinsically
incorrect. New aliases can have other provenance; the first captured bridge
is not a complete pristine-source certificate. Some requested revisions are
legitimate no-ops, and provided input reuse must not be banned blindly.

The new live Synthea control also shows the mechanism: after first producing
5,228 rows from raw claim transactions, a later invocation whose model_intent
explicitly asks to union intermediate cost models instead selects columns
from cost. Outer repair writes can also carry content without model_intent.
That observation motivates tracing whether changed caller intent reaches
the module and whether generated-target data is being mistaken for original
business evidence. It is not sufficient grounds for a default input ban,
automatic SQL rewrite, additional model call or score adjustment.

Evidence: runs/spider33_20261026/target_projection_reuse_closed_audit_r1.json,
experiments/spider33/audit_target_projection_reuse.py and its 17 parser tests.
