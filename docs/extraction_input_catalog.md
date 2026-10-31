# Bounded Optional Input Catalog

`prepare_input_catalog` is an opt-in public utility for callers that have a
primary input plan but want the SQL module to reconsider a few public upstream
alternatives. It does not infer an authoritative population, call a model,
generate an answer, force a JOIN type or change any source rows.

```python
import json
from tableflow.extraction import (
    ExtractionEntry, prepare_input_catalog, inline_logical_inputs,
)

definitions = [{
    "name": "paying_customers",
    "sql": "SELECT c.* FROM customers c WHERE EXISTS "
           "(SELECT 1 FROM orders o WHERE o.customer_id=c.id)",
}]
catalog = prepare_input_catalog(
    datasource_specs,
    definitions,
    primary_inputs=["customers"],
    candidate_inputs=["paying_customers"],
    cache_directory=owned_cache_directory,
    maximum_candidates=2,
    candidate_timeout_seconds=5,
)
if catalog["status"] != "prepared":
    raise RuntimeError(catalog["reason"])
result = ExtractionEntry(...).extract(
    question="List paying customers.",
    datasource_specs=catalog["preferred_datasources"],
    semantic_context=json.dumps({
        "input_catalog": catalog["input_catalog"],
        "public_upstream_definitions": definitions,
    }),
)
if result.get("success"):
    portable_sql = inline_logical_inputs(
        result["last_sql"], catalog.get("prepared_definitions") or []
    )
```

The original `customers` relation remains available. The caller supplies actual
authorized upstream definitions, not a downstream proposed answer or hidden
reference output. The model may select the alternative, keep the primary input,
or report an ambiguity. There is no automatic filtering, deduplication, NULL
filling or assumption that the initial plan or candidate must be correct.

At most two optional preparations are attempted, including failures. There is
also a shared extra SQL-preparation time allowance, five seconds by default;
filesystem loading is not an OS-level hard timeout. Unsupported candidates,
cycles, duplicate/unsafe definitions, failed roundtrips and exhausted allowances
are reported as skipped without removing the verified primary inputs. An invalid
primary plan remains invalid; a successful optional candidate cannot disguise it.
The combined graph retains the existing definition limit for portable expansion.
Case-equivalent candidates are not duplicated or allowed to replace a primary.

The utility reuses the existing read-only logical-input loader, preserving full
row multiplicity, NULLs and typed values. Cache/native-loader roundtrip checks
remain mandatory. It makes no model requests. Callers own the cache directory
and its lifetime, including any attempted preparation artifacts; use an owned
temporary directory for request-local inputs. Original sources remain available
in the returned metadata if the caller explicitly chooses a separate fallback.

## Connector Policy

The experimental Spider connector exposes `--module-input-mode logical_catalog`.
It retains the literal primary plan, retrieves public candidate definitions
using the existing task/field lexical ranker, and translates at most two optional
inputs through the same strict public-graph compiler. Truncated retrieval
previews are never executed: full current definitions are read and validated.
The current output model, previously module-written model names and candidates
depending on those known generated outputs are excluded from automatic discovery.
Missing or ambiguous metadata is not resolved by guessing.

Candidates are materialized as ordinary native inputs. The actual Entry packet
records their names and evidence; at most2000 serialized characters of optional
definition records are added to semantic context, with truncation marked. This
can increase schema/sample tokens and preparation latency. No lower cost or
unchanged token footprint is claimed before actual measurement.

The project and SQL-module request budget remains shared. This policy does not
start additional model calls itself and does not increase the permitted request
count, enable extra grace, alter the official scorer or reuse old answers.
`all` and `logical` defaults are unchanged; the control profile does not add the
catalog. Explicit `input_scope="all"` remains available through the caller.

The existing paired wrapper has an opt-in `input_aware_catalog` policy combining
input-aware context and this catalog. It is a combined candidate policy, not an
isolated ablation. Do not launch it without a fresh explicit spending approval.

## Verification And Limitations

137 offline regression tests passed at the initial checkpoint, including actual
Entry/native execution with a mocked model selecting an alternative that the
outer proposal omitted, keeping the primary input without forced filtering,
default/control compatibility, failure-count limits and graph/NULL preservation.

A zero-model public-data probe on2026-10-23 reproduced the latest failed task's
first input plan, exposing one additional publicly retrieved relation alongside
the original five. Its43435 input rows had zero prepared-versus-expanded full-bag
differences. The full probe took about5.29 seconds, including source export and
verification. Temporary input files were removed by their owning context.

This checks input availability and semantics preservation, not model selection
quality or a new task success. No golden data, official output or scorer metadata
was used by that probe. The previous complete scored pair still has0/1 in each
arm, the established full-cohort best remains16/62, and the>=33% target is not
achieved. The catalog is experimental and remains off by default until a fresh,
budgeted actual-model comparison demonstrates a quality/cost benefit.

## Actual-Context Module Replay

`experiments/spider33/run_catalog_replay.py` prepares the next diagnostic without
reconstructing a partial task prompt. Its default mode forbids network requests,
verifies239 original public file hashes and the captured actual Entry packet,
and preserves the baseline question, required fields and semantic context exactly.
Unknown caller variable overrides or unexpected product/source drift fail before
credential loading. The candidate keeps the same question and output contract;
only available inputs, their bindings and optional public definitions differ.

This is an Entry/module replay, not a new full-project run or official task score.
Both profiles receive the same current enhanced flags and common native8192-token
transport policy. Any explicitly authorized paid run has at most two actual model
requests per profile and four total, including failures and fallback; redirects
and transport retries are disabled. It stops on unknown/incomplete request state
or upstream error rather than automatically retrying. Generation success and
artifact-save success are recorded separately, with durable request/accounting
journals. Runtime and public input evidence are frozen before dispatch.

The actual-context offline gate completed with zero model/quota requests, and
six zero-network guard tests passed (four generic and two combined replay tests).
The previous39-request full pair is closed; its spare request is not reused.
At that preparation checkpoint, the separately requested four-call authorization
was still unanswered. Preparing or passing an offline gate is not spending consent.

## Authorized Module Comparison, 2026-10-23

The user subsequently approved up to four actual requests, at most two per
profile. `runs/spider33_20261022/catalog_replay_paid_r1` finished with only one
request per profile; no spare requests were consumed or full tasks rerun.

| Measure | Original inputs | Optional input catalog |
| --- | ---: | ---: |
| Actual model requests | 1 | 1 |
| Module execution including artifact export | 30.11 s | 21.71 s |
| Provider input tokens | 12,345 | 13,208 |
| Provider output tokens | 669 | 673 |
| Output rows | 192,497 | 192,497 |
| Excess rows against reference | 15,080 | 15,080 |
| Missing reference ID/value-bag rows | 0 | 0 |

The original route selected the staging users relation. The catalog route
selected the public curated seller relation, so input selection did change.
However, it still used LEFT JOIN for both seller and venue enrichment and
retained unmatched listings. It has12,106 rows without seller information and
3,158 without venue information, overlapping on184 rows. Their union is15,080,
equal to the excess population. Both outputs include all177,417 reference rows
in an exact same-name string-bag diagnostic, with no missing reference columns.
This is a post-hoc localization, not an official task score or an instruction
to automatically filter NULLs or change all joins to INNER JOIN.

Observed account deduction was USD0.022962 for the pair; the final balance
snapshot was USD234.008568. Input tokens rose by863 in the candidate request;
the single shorter latency observation does not establish a speed advantage.
There were two starts/two completions, no HTTP errors or unknown usage, and
all69 archived runtime files passed hash verification. No automatic expansion.

`audit_catalog_replay.py` records read-only post-hoc checks in `offline_audit.json`.
Actual Entry packets, original public-input hashes, SQL, completion text and
accounting are saved. Raw outbound HTTP message bodies were not archived and
are not claimed as captured wire evidence. Original reports remain unchanged.

Conclusion: the availability mechanism affected source choice, but this sample
demonstrated no new correct task. The default stays unchanged/off. Full-cohort
best remains16/62 (25.8%); the>=33% target remains unmet. Any future join/cardinality
diagnostic should use caller/public semantics, not the reference population,
and any new paid work requires separate authorization.
