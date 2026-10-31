# Archived post-baseline experiments

The active Extraction runtime was restored on 2026-10-18 to the exact 30
Python files measured by `runs/extraction_routing_compare_20261017/control`.
That historical run scored 39/60. This is not a new live model score.

Files ending in `.py.txt` preserve experiments that are not part of this
baseline. They are deliberately not imported or collected as active tests.
The complete pre-restoration source and tests are preserved in
`runs/extraction_baseline_restore_20261018/pre_restore_source_and_tests.zip`.
The measured upgraded snapshot also remains in
`runs/extraction_trusted_contract_20261018/upgraded_source.zip`.

To investigate an archived variant, use an isolated checkout and its complete
source snapshot. Copying only a test or helper into the baseline is insufficient:
the experiments depended on changes to the agents and core/repair tools.
Historical results and ledgers remain unchanged.
