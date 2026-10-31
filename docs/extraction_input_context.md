# Input Definition Context

The optional public `rank_input_definitions` utility retrieves caller-supplied
upstream SQL definitions before query planning. It does not run SQL, call a model,
select an authoritative population, or use task IDs, hidden scores or source rows.

This addresses a different failure from SQL syntax: an input named `customers`
may already mean people with completed purchases, not every registered account.
The planner needs that public definition before choosing its sources. Preserving
an already selected input graph cannot repair a caller's incorrect input choice.

```python
import json
from tableflow.extraction import ExtractionEntry, rank_input_definitions

evidence = rank_input_definitions(
    "Purchase details for paying customers",
    [{
        "name": "paying_customers",
        "description": "Customers with completed purchases",
        "sql": "SELECT a.* FROM accounts a WHERE EXISTS "
               "(SELECT 1 FROM purchases p WHERE p.account_id=a.id AND p.complete)",
        "dependencies": ["accounts", "purchases"],
        "path": "public_models/paying_customers.sql",
    }],
    maximum_characters=4500,
)
result = ExtractionEntry(...).extract(
    question="Purchase details for paying customers",
    datasource_specs=datasource_specs,
    semantic_context=json.dumps(evidence),
)
```

Ranking uses public names, descriptions and declared dependency names. Exact
caller-selected `seed_names` and their unambiguous dependency edges can be
included first; seed order is retained. Similar names are not inferred edges.
Cycles terminate, disabled definitions are excluded, and ambiguous references
are not bound to an arbitrary implementation. Public definitions may themselves
be wrong: the planner must still compare them to the request.

The serialized selected list fits `maximum_characters`. SQL preview size has a
separate limit; long definitions show both ends and are explicitly marked
`sql_truncated`. If a full SQL preview cannot fit, the record retains its name,
provenance and dependencies with `definition_omitted_for_budget`. Previews are
not executable substitutes for the original definitions, which must remain
accessible. The caller remains responsible for supplying only authorized data.

This complements `prepare_logical_inputs`: first make an informed input choice,
then preserve its complete semantics during downstream generation. Neither
utility changes `ExtractionEntry` defaults automatically.

The Spider connector has an opt-in `--module-context-mode input_aware` policy.
It replaces part of the same 12000-character preview allowance with at most
3000 characters of public model descriptions and 4500 characters of definitions.
The remaining allowance retains ordinary file previews; source schemas and file
inventory remain accessible. Literal DBT refs are inspected without executing
Jinja. Commented, quoted, dynamic or ambiguously qualified refs do not create
guessed graph edges. Defaults and frozen historical runs remain unchanged.

Offline context coverage and unit tests establish bounded evidence delivery,
not improved answer accuracy. No quality claim or full paid rollout is warranted
until a new frozen scored comparison demonstrates an actual gain.
