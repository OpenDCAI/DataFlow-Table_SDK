# Compatible DBT Metadata: Zero-Model Execution Repair

## Verified Failure

The closed Airbnb off/on contract-fragment diagnostic made 40 real model requests in total, but neither arm delivered a candidate. The original resolver merged compatible descriptions and tests only inside generation context. DBT still encountered the original duplicate model patches in the actual project, so successful SQL generation did not imply successful project compilation.

This is independent of SQL correctness. The unchanged fixed62 score remains 20/62 (32.3%); it is not increased by this diagnostic.

## Opt-In Change

`experiments/spider33/consolidate_public_metadata.py` merges only compatible public model declarations in an isolated working copy. It keeps the existing complete column order, descriptions, test settings and model configuration. Conflicting declarations are left unresolved, not selected using a score. Duplicate YAML keys, anchors, unsafe paths, oversized documents and Jinja control flow are rejected or left untouched.

Original bytes and before/after hashes are saved outside the project. All planned hashes are checked before applying writes; a partial write failure rolls back exact prior bytes. No SQL, database rows, model allowance or hidden reference data are changed. Text formatting/comments in rewritten YAML are not preserved; their original bytes remain in the audit backup. The supported guarantee concerns parsed YAML content, not byte-preserving formatting.

`worklist_consolidated_metadata.py` provides an explicitly disabled-by-default wrapper. When selected, it performs reconciliation before public worklist and upstream planning, not just before the final DBT build. This matters because duplicate declarations had also caused the deterministic worklist to abstain before generation. Existing runtime defaults and the running BIRD experiment are unchanged.

## Offline Evidence

| Check | Observation |
| --- | --- |
| Regression tests | 25 tests passed with the existing public-contract tests, including real worklist admission, rollback and HTTP blocking |
| Fixed62 public metadata scan | Only `airbnb001` would change; three compatible duplicate model declarations |
| Saved-SQL replay, before reconciliation | Actual DBT parse reproduced duplicate-patch compilation failure |
| Same SQL, after reconciliation | Actual DBT parse passed; all 12 models built successfully |
| SQL bytes | All SQL hashes identical across metadata reconciliation |
| Reconciliation time | About 0.063 seconds locally; subsequent ordinary DBT execution is separate |
| Official whole-task matcher | 0, with no scorer error |
| Additional model calls / API cost | 0 / USD0 |

The matching host/listing output had 17499 rows in both candidate and reference and passed. The MoM output had 12175 rows versus 3 and failed. Thus this repair makes the candidate executable but does not itself fix the aggregation population/grain. Reference counts were read only after candidate construction for diagnosis; they are not used by the resolver, worklist or generation prompts.

The first replay used unsupported submission metadata (`answer_type=db`) and therefore did not measure SQL accuracy. It is retained as `airbnb_metadata_consolidation_replay_r1`. The corrected `r2` uses the official wrapper's supported `file` type; a regression test now exercises that metadata path. Neither replay replaces any formal outcome, and neither is a fresh model evaluation.

## Next Validation Boundary

Keep the prototype opt-in. A future isolated fresh experiment must give both arms the same public inputs, model, source and 20-call allowance; the only changed axis is physical metadata consolidation. The old arm can retain its in-memory compatible-contract resolver. Measure task score, completion, actual request count and elapsed time, not compilation alone. Do not merge a diagnostic win into the fixed62 score. No new paid Spider diagnostic was launched while BIRD's shared account window was active.

Evidence: `runs/spider33_20261027/public_metadata_consolidation_scope_r1.json` and `runs/spider33_20261027/airbnb_metadata_consolidation_replay_r2/{report.json,normalization_audit,posthoc_failure_profile.json}`. All original trial evidence and public source hashes were verified unchanged.
