# Contract-first complete-task diagnostic and output interface repair

## Closed diagnostic, not a new score

The fixed task was Netflix001, selected after the prior four-call draft-influence
diagnostic. This is a known-failure diagnostic, not a random generalization
sample. Both enhanced-profile arms passed zero-API offline preflight. Their
product, public input hashes, module flags and scoring policies matched; only
`module_generation_mode` differed. Both retained all inputs, native8192,
20 shared actual HTTP requests, zero grace/retries, project HTTP90s, module
HTTP180s, isolated scorer360s, and an1800s infrastructure watchdog.

The announced financial protection was observed USD2 stop-dispatch, with an
account reserve of USD50. This is not a server billing cap. The immutable
runtime archive and source fingerprints live at
`runs/spider33_20261024/contract_pair_r1/`.

The proposal arm stopped after17 starts and17 terminal records:16 HTTP200
responses with known usage, followed by one `ReadTimeout` without HTTP status
or known usage. No paid retry occurred. Its task record is `infra_failure`,
not an official model error. The contract-first arm was never dispatched.
There is no paired correctness or latency result.

Observed account decrease was USD0.379120; last observed availability was
USD194.483088. Reported known input/output/cache tokens were354985/26539/52122.
Unknown usage was not assigned zero cost; its isolated charge cannot be
reconstructed from the local ledger. Runtime hashes matched at termination.
The launcher refuses reuse and did not expand to more tasks.

## Concrete model-scope drift

The fourth module generation targeted the category-mapping model. Its caller
proposal explicitly returned `category_id`, `category`, `updated_at_utc`.
The generated query instead returned program-detail fields `title`, `genre`,
`premiere_date`, `renewal_status`, `updated_at_utc`; both category fields were
absent. The full request packet and output are retained, not reconstructed
from a later workspace. This establishes output-interface drift, but does not
by itself establish whether the project objective, missing public metadata,
or another part of the prompt caused the model to choose the wrong subtask.

The module question carries both a model-specific request and the whole-project
objective. The outer proposal is explicitly untrusted. Where public YAML has
no column contract, the previous adapter supplied no required columns and
could accept executable SQL for a different model role.

## Bounded generic repair, experimental only

`declared_projection_columns` in the product's output-contract utility can
recover explicit SELECT output names without executing SQL/Jinja or reading
expected answers. It supports a bounded, sole wildcard over a local CTE whose
projection is explicit. Unknown physical stars, ambiguous names, renamed CTE
interfaces, UNION BY NAME, unknown templates, multiple statements and DDL
return no inferred interface. No business predicates, join keys or SQL
expressions are certified by this utility.

The adapter uses this only in opt-in `contract_first` fallback when no public
column list exists and a caller SQL proposal is necessary. Existing public
columns remain authoritative. The inferred names are recorded with explicit
caller-interface provenance, passed through `required_columns`, and checked
by the existing output-contract enforcement before a model file can be written.
No extra generation, validation model, automatic retry or new request allowance
was introduced. Default `proposal` behavior is unchanged.

Real Entry integration tests show that even an upstream agent claiming success
cannot write a result whose structured output misses the required interface.
These tests stub the model and are not accuracy evidence. The repair was made
after the diagnostic terminated; it is not retroactively attributed to it.

## Negative audits and next evidence

The uniform62-task saved-input audit found exact newly generated target
self-reads only in Activity001 (three recorded module outputs). One other
observation referenced a target already present in the official initial input.
This audit matches exact model-stem/table identities only; aliases and unknown
SQL remain outside its coverage. It does not justify blanket deletion of
provided tables or imply that self-read is the overall cause of low accuracy.

A separate exact-projection audit found four comparable calls without public
column lists in the original62; none showed this shape drift. The new partial
Netflix diagnostic has two comparable calls and one drift. Unresolved stars
and unparseable projections are unknown, not counted as conforming. The new
guard therefore addresses an observed failure, not a demonstrated cohort-wide
gain or an explanation of the17/62 score.

The next complete-policy test requires fresh offline proof/runtime snapshots;
the previous paid pair must not be restarted or reused. No second62-task
cohort is authorized. Fresh formal performance remains17 confirmed correct
out of fixed62 with three transport-unknown outcomes;33% is still unachieved.

Final offline regression:304 passed,1 Windows symlink-privilege skip in58.30s.
No model requests were made by these tests. Diff whitespace checks passed with
only pre-existing line-ending warnings.
