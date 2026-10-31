# Public output constraints: value-domain replay

## Why this check was necessary

Seven wrong Spider tasks violate declared public output requirements, but a
generic Python checker must not be assumed equivalent to native DBT/SQL tests.
This replay runs the actual native DataFrame-to-record conversion followed by
the same `validate_output_contract` used by ExtractionEntry. It does not invoke
models, regenerate SQL, edit data or choose answers using official scores.

## Found and repaired

The first replay found one real mismatch: Recharge001 exposed `CHARGE_ID`,
`CUSTOMER_ID`, `ADDRESS_ID` and `TITLE`; the declaration used lowercase names.
Native DuckDB accepted the column identities while the Python checker falsely
reported missing columns. This did not change an official pass count, because
the historical task was wrong independently and the prototype was not enabled.

The generic API now offers an explicit `case_sensitive_columns=False` policy.
It uses ASCII identifier case matching, not Unicode folding or value collation.
Default callers keep exact matching. Ambiguous result schemas are unverified;
data values and output labels are unchanged. The DBT public-declaration adapter
opts in explicitly. NULL and uniqueness checks continue to run on matched
columns, not just a renamed or sampled preview.

The repeated fixed-output replay has **45 agreeing models and zero observed
semantic disagreements**. Coverage is limited:13models exceed the20,000-row
replay cap,10public interfaces and1relation identity are unverifiable,26models
have no strong declared constraints, and5tasks lack a submitted database.
These are explicit abstentions, not successful validations or additional passes.

## Transfer checks and remaining limits

The lightweight benchmark's60saved SQL outputs all execute;52still match their
expected results. All60public delivery-column contracts were checked, with no
alarm on a correct saved candidate. None of the eight wrong outputs is exposed
by column names alone, illustrating why structural validity is not semantics.
This is a saved-output replay, not a new model-quality measurement.

Executable fixtures also demonstrate that native SQL NaN and pandas missing
values can disagree. We have **not** claimed universal SQL/Python equivalence
or enabled the prototype as a production default. Native NaN/collation and
lossy DataFrame numeric conversions remain adoption concerns. No blind fill,
row deletion, deduplication or weakening of user requirements is introduced.

Historical BIRD feedback is text rather than full typed result rows, so this
contract replay cannot truthfully certify those outputs. Prior BIRD execution-
feedback and binding-scope replays remain separate evidence, not a new score.

The paid candidate result remains18confirmed/62; no additional paid request
was made and no new spending allowance was opened after the prior USD20 stop.
The focused offline suite passed110tests, including real Entry handoff,
declared-plan compatibility, public DBT contracts and interactive BIRD feedback.
An additional bounded Pendo two-arm model test has been requested separately;
it has not been launched and is not evidence in these results.

## Evidence

- `runs/spider33_20261026/public_contract_value_domain_r1.json`: original
  mismatch observations; the artifact is preserved.
- `runs/spider33_20261026/public_contract_value_domain_r2.json`: fixed replay,
  source-summary provenance and code hashes.
- `runs/spider33_20261026/lightweight_public_column_replay_r1.json`: all60saved
  SQL outputs and public-only column requirement checks.
- `experiments/spider33/replay_public_contract_value_domain.py`: bounded,
  read-only replay with HTTP disabled.
