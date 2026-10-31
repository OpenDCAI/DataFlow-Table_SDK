# BIRD-SQL Failure Evidence and Low-Cost Next Steps

This is diagnostic evidence, not a claim of a new benchmark accuracy. The fixed
33-question paired run is stored in `runs/bird_sql_20261026/source_pair_r2`.
The original 52-profile and current Extraction snapshots are not changed by
the experiments below. Official reference outputs are used only in analysis.

## Verified Findings

### First-generation inputs

All 33 paired first-request snapshots have equal SHA-256 hashes in
both arms; the snapshot files themselves were verified against those hashes.
Thus these first SQL-generation requests have identical inputs. Different
first model answers on such pairs cannot by themselves demonstrate a code
improvement. Later validation/repair behavior can still differ and needs its
own evidence. Do not infer broad regression or improvement from one answer.

`failure_observations.json` refreshes this audit as more jobs finish. It also
separates output-column-count mismatches, missing source literals, SQL execution
errors and unresolved result mismatches. These flags overlap and are not an
exhaustive or automatically causal classification.

### Output shape: question 1

The current output contains school names plus three eligibility rates. Its rate
column alone exactly matches all three reference values, but the reference
expects one column, not two. The reported score remains zero. This supports an
output-contract issue rather than a need for longer SQL search on this case.
No reference-based column removal is added to generation or scoring.

### Source value spelling: question 89

The current query uses `East Bohemia`, but the original source value is
`east Bohemia`. The captured first prompt exposes only `Prague` and
`central Bohemia` as examples for `district.A3`; the required spelling is absent.
The scalar COUNT returns one row containing zero, so the empty-result trigger
does not catch this. This is a source-value-grounding failure, not a transport
timeout. A unique-looking source value is still not proof that a field binding
or filter interpretation is correct.

### Numeric execution: question 880

The generated SQL uses FLOAT casts. A read-only replay on the original sources
produced these values:

| Execution | Percentage |
| --- | ---: |
| SQLite, original generated SQL | 32.50155167390781 |
| DuckDB, original generated SQL | 32.501556396484375 |
| DuckDB, diagnostic FLOAT-to-DOUBLE variant | 32.50155167390781 |

Both arms pass SQLite EX on this question but fail exact returned-table match.
This is a real precision distinction between the runtimes, not a stale monitor.
The diagnostic variant is not substituted for a scored submission. A general
candidate improvement is to make execution precision visible in generation
context and prefer DOUBLE for analytics unless lower precision is explicitly
required. Do not silently rewrite an explicitly requested type.

DuckDB documents FLOAT as single precision and DOUBLE as double precision in
its [numeric type documentation](https://duckdb.org/docs/stable/sql/data_types/numeric.html).
SQLite documents REAL as an eight-byte floating-point value in its
[datatype documentation](https://www.sqlite.org/datatype3.html).

### Ambiguous public instructions are not automatically agent mistakes

In question 28, the public question asks for DOC type. The supplied data
dictionary describes `DOCType` as the text description and `DOC` as the numeric
code. The reference returns the latter. That is an interpretation issue for
human review, not permission to tune generation to the hidden reference.

In questions 197/198, the public arithmetic hints and the reference's
join-expanded per-molecule aggregates do not describe the same straightforward
calculation. For example, question 197's generated AVG of an oxygen indicator
returns about 0.0824, while the reference's grouped joined counts average about
116.653. Keep the strict official-rule failure, but do not claim every such
failure establishes a lack of agent reasoning. No gold-driven query patch is
introduced.

## Bounded Value-Context Prototype

`experiments/bird_sql/value_context.py` retrieves relevant observed spellings
from existing profile samples, without a database-wide search, embedding model,
SQL rewriting or an additional LLM request. Every value retains its physical
table and column. Ambiguous case variants remain separate observations. Missing
sample matches are not treated as absence from the full source.

The first-128-row public-input replay over the fixed 33 questions found matches
in 20 questions. The largest resulting context is 656 characters; total ranking
time is 1.771 seconds, excluding initial sample loading. These are coverage and
overhead measurements, not 20 rescued questions or an accuracy increase.

Eleven tests passed, including the real ExtractionEntry receiving this context
through an opt-in schema hook with scripted generation and all HTTP blocked.
The source data and generated SQL are not modified. This prototype is not enabled
in the fixed paired run and has not yet had a paid correctness validation.

## Accounting and Next Validation

One current-arm request for question 94 reached the 600-second read timeout.
Its start and terminal error receipt are preserved with unknown token usage;
it is unscored, not a zero-cost or model-quality failure. It is not retried.
The coordinator continues only never-started jobs within the original observed
$3 window, stopping at three infrastructure failures or an authentication error.

The run has now closed after all 66 scheduled jobs. Question 1472 also had a
transport error during repair and is excluded from valid quality results. Both
arms pass 16 of the 31 common-valid tasks. The full accounting and exclusions
are in `extraction_bird_sql_results_20261026.md`.

Question 1472 additionally exposed a generic false contract: its source note
about the first four strings of a date was treated as a four-row output limit.
The production parser was fixed after this run, with regressions for text slices
and real entity limits. No historical task score is changed by that fix.

Next useful tests are small isolated mechanism pairs, not another immediate
full benchmark sweep: source-value context, precision context, and the already
prepared Spider F1 related-calculation-context pair. A successful diagnostic
would justify a separately frozen whole-cohort validation, not a union of the
best historical answers.
