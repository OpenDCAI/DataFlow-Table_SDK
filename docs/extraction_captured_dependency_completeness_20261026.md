# Captured Dependency Context: Coverage and Budget

## Evidence

The previous turn repaired a genuine execution-dependency defect, but no saved
Spider final SQL was identified as affected. This follow-up instead inspected
actual module context at the first saved invocation of each model. It did not
change SQL, sources, output contracts, the frozen pair or any task score.

The fixed62 closed report contains 60 hash-verified summaries and 112 first
model invocations. Of these, 33 lack a matching original public worklist item
or captured request; 53 have no existing unambiguous explicit dependency.
The remaining 26 models across 14 tasks support this audit. Two jobs have no
summary. These exclusions are not scored as wrong or claimed as covered.

The actual request snapshot, original public schema and dependency definition
hashes were verified. The audit uses original public metadata and captured
invocation-time physical aliases; aliases may include earlier generated tables.
It does not certify a pristine invocation-time state or every model input.
No answer labels select the public definitions.

## Findings

- 22 of the 26 eligible model requests lack at least one required-for-context
  direct definition in their captured logical documentation packet. This is
  not proof the outer agent lacked file access, nor that each absence caused
  an incorrect answer. The other four require no direct SQL expansion because
  the declared inputs were already exposed as physical aliases.
- Simulated use of the existing recursive retriever produces truncated context
  for five models. Maximum serialized packet length is 59,086 characters.
  This is a packet-size measure, not token count or complete prompt size.
- Reusing the existing generic rank_input_definitions retriever with explicit
  direct seeds, no ancestor expansion and a 16,384-character selected-list
  budget fits every eligible direct-definition set in full. No partial SQL
  definition is presented as complete. Overall packet metadata is outside the
  selected-list budget; maximum observed whole packet is 13,340 characters.
- This direct-only packet omits ancestor SQL and macro implementation details.
  It is not executable closure, a source filter, an execution plan or a
  guaranteed-correct answer. Any later generation must retain a way to inspect
  unresolved ancestors rather than inventing physical tables.

## Synthea Example

The public cost declaration explicitly names four financial-event upstreams.
Their complete SQL texts total 10,989 characters. The captured first module
request has no logical-definition packet for them. Expanding all ancestors
with the current retriever yields 33 definitions and 57,671 serialized
characters, including a truncated int__assign_all_visit_ids definition.

A direct-only packet preserves all four original definitions in full and is
13,149 serialized characters (12,787 for the selected-document list). This is
about 77% fewer characters in this documentation component, not a demonstrated
77% reduction in whole-prompt tokens, latency or API cost.

The earlier actual Entry replay still proves only that the captured erroneous
SQL yields 18,075 rows and the public unique-key constraint rejects it. No
model has been shown to repair this task using either packet in this follow-up.

## Validation and Next Step

Fifteen local capture-validation and existing context-retrieval tests pass,
including explicit budget-stop/unscored handling, immutable request identity,
complete direct definitions and oversized-definition omission without a fake
complete SQL preview. The first audit attempt incorrectly reused a scorer
receipt verifier, which rejects intentionally unscored budget stops. The new
context-only verifier checks path, hash and task identity without interpreting
or changing scores. No raw evaluation artifact was edited.

R1 coverage and R2 budget-measurement reports are separate retained artifacts.
No model, quota or scoring request was made; no paid trial is running.
The Synthea off/on public-constraint experiment remains separately frozen and
awaiting approval. Direct-only dependency documentation is not silently added
as a second experimental axis. Formal results remain 18 confirmed correct
out of fixed62, with seven unscored outcomes; the 33% goal remains unverified.

## Artifacts

- `runs/spider33_20261026/captured_dependency_completeness_r1.json`
- `runs/spider33_20261026/captured_dependency_completeness_r2.json`
- `experiments/spider33/audit_captured_dependency_completeness.py`
- `experiments/spider33/test_captured_dependency_completeness.py`
- `src/tableflow/extraction/core/context_retrieval.py` (existing retriever, unchanged)
