# External Dataset Execution Audit (SheetRM and Finch)

Date: 2026-07-20

## Scope and constraints

This audit covers the standardized datasets at:

- `Dataflow-Table/data/SheetRM_180`
- `Dataflow-Table/data/Finch_172`

It reviews `processing_sdk_cc/bench/build_external_datasets.py`,
`processing_sdk_cc/internal/bench/external_offline_scorer.py`, and the benchmark
runner's public input boundary. No provider was called and no runtime file was
changed.

The terms used below are deliberately narrow:

- **Artifact validity** means that an output file exists and can be opened as an
  Excel workbook. It says nothing about whether the requested edits are correct.
- **Logical workbook exact score** means the current Finch comparison over sheet
  names, cell values/formulas, cell styles, and merged ranges. It is not a bytewise
  workbook comparison and does not cover every Excel object.

## Summary

| Dataset | Directories | Valid objective JSON | Local runtime input | Workbook Gold | Grounded and workbook-scoreable | Current metric |
|---|---:|---:|---:|---:|---:|---|
| SheetRM | 180 | 180 | 180 | 0 | 0 | Intended artifact validity; current evaluator adapter is incompatible |
| Finch | 172 | 172 | 162 | 151 | 141 | Logical workbook exact score for tasks with `gt.xlsx` |

All 180 SheetRM input workbooks and all 151 Finch `gt.xlsx` files passed an
offline OOXML package integrity/CRC check.

## Runtime and Gold isolation

The benchmark runner constructs `ProcessingTask.input_paths` exclusively from
files under each task's `raw/` directory. Top-level `gt.*`, `eval.py`, and
`task_meta.json` are not included in the runtime input manifest.

`public_task_payload()` selects one public objective field and does not copy the
rest of `task_meta.json`. Finch has 18 tasks with a `reference_text` field in
metadata; the field is not exposed in the public payload. The offline scorer
marks its report as `visible_to_runtime=False` and `used_for_repair=False`.

Risk: `reference_text` is excluded by payload construction, but its key does not
match the runner's sensitive-key regular expression. The current boundary is
safe because the payload is allow-listed. A future change that forwards metadata
more broadly must treat `reference_text` as oracle data.

## SheetRM findings

### Executability

- 180/180 task directories contain a non-empty objective, `input.xlsx`, one raw
  workbook, and `eval.py`.
- `input.xlsx` and the single file in `raw/` are byte-identical for all 180 tasks.
- The tasks reuse 25 source workbooks.
- All 180 input workbooks are valid OOXML packages.

### Scoring coverage

The generated evaluator is intended to check only:

1. an output path exists;
2. the suffix is `.xlsx` or `.xls`;
3. `openpyxl` can load the workbook;
4. the workbook has readable sheets/cells.

It never evaluates the instruction, modified cells, formulas, formatting, sheet
operations, charts, or preservation. An unchanged input workbook can pass.
SheetRM results from this evaluator must be reported as **artifact validity**, not
accuracy, correctness, or task success.

There is also a current adapter mismatch. Generated SheetRM evaluators expose
`evaluate(output_path, task_dir) -> dict`, while `OfflineBenchmarkScorer` calls
`evaluate(output_paths) -> float`. All 180 generated evaluators share this
signature. Without an adapter, scoring returns an evaluator error before workbook
validity is measured. `score_external_task()` then sets `scored=True` even when
that error is present, which can incorrectly turn scorer integration failures into
zero-score model failures. Current runs must report this as an evaluator failure,
not failed artifact validity and not failed accuracy.

Input feature incidence confirms that semantic evaluation would need broad
workbook coverage: 110 tasks contain tables, 54 defined names, 27 conditional
formatting rules, 18 merged-cell structures, and 130 custom row properties.

### Conversion risks

- The converter docstring calls the evaluator "checklist-style", although the
  generated evaluator contains no task checklist.
- `convert_sheetrm()` always writes to the default data directory and does not
  honor the CLI `--output-dir` path used for the other converters.
- The evaluator accepts `.xls`, but then loads it with `openpyxl`, which does not
  support legacy `.xls` workbooks. The advertised suffix coverage is wider than
  the implementation.

## Finch findings

### Executability and format contract

- 172/172 metadata files parse as JSON and contain a public objective.
- 162/172 tasks have at least one local file under `raw/` and are grounded local
  processing tasks.
- Ten tasks have no local input. They are mainly web-search/data-entry tasks and
  should not be mixed with offline file-transformation accuracy.
- 151/172 tasks have `gt.xlsx`; 141 tasks have both local input and `gt.xlsx`.
- The remaining 21 tasks use text references, PDF/DOCX references, or no local
  workbook Gold. The current Finch scorer correctly marks missing `gt.xlsx` as
  unscored.

The documented standardized layout says `input.xlsx`, but 147 tasks contain a
top-level file named `inputxlsx`. The cause is a missing dot in the first-XLSX
copy expression in `convert_finch()`. The current runner is unaffected because it
reads `raw/`; other standard-format consumers may fail to discover these inputs.

The converter also writes every reference file as `gt.<extension>`. Multiple
references with the same extension would overwrite each other. The standardized
metadata does not retain an explicit reference-file manifest, so this cannot be
audited after conversion.

### Scoring coverage

The Finch scorer performs a strict binary comparison of:

- ordered sheet names;
- cell values and formula strings (`data_only=False`);
- cell font, fill, border, alignment, number format, and protection;
- merged-cell ranges.

It treats `None` and an empty string as equivalent and uses `1e-9` numeric
tolerance. This is a useful deterministic logical workbook score for the 151
tasks with `gt.xlsx`.

The scorer does not compare several workbook objects present in the Gold files:

| Object outside current scorer | Finch Gold tasks containing it |
|---|---:|
| Column dimensions | 149 |
| Formulas (covered as cell strings) | 127 |
| Custom row properties | 105 |
| Defined names | 102 |
| Freeze panes | 40 |
| Charts | 34 |
| Images/media | 16 |
| Hidden sheets | 8 |
| Data validations | 8 |
| Conditional formatting | 4 |
| Excel tables | 1 |

Formulas are included in the current cell comparison; the row is shown to make
the workbook population clear. The other listed objects can differ while the
current scorer still returns success. Consequently, the metric is logical exact
within its declared scope, not full workbook fidelity.

### Operational risks

- `_pick_workbook()` scores the first discovered XLSX/XLSM output. Runs that
  emit multiple workbooks need deterministic output selection before scoring.
- Formula strings must match exactly; semantically equivalent formulas can fail.
- Cached formula results are not recalculated or compared by this scorer.
- Workbook-level structures such as names, charts, validations, dimensions, and
  print/view settings are outside the score.
- Non-XLSX Finch tasks are unscored by the current external scorer and must not
  enter the workbook-accuracy denominator.

## Recommended execution cohorts

Use separate denominators and labels:

1. **SheetRM artifact-validity cohort:** 180 tasks after the evaluator signature
   adapter is repaired. Report valid/openable outputs only. Until then, report
   evaluator errors. Use manual or a future task-aware evaluator for semantics.
2. **Finch grounded workbook cohort:** 141 tasks with local input and `gt.xlsx`.
   This is the cleanest current end-to-end accuracy cohort.
3. **Finch generation/retrieval cohort:** 10 tasks without local input. Track
   separately because they require retrieval or source generation.
4. **Finch non-workbook-oracle cohort:** 21 tasks without `gt.xlsx`. Keep unscored
   until dedicated text/PDF/DOCX evaluators are available.

Before a full provider run, repair or regenerate the Finch top-level input names,
preserve a reference manifest, and record the exact scorer scope in each summary.
These are dataset-contract fixes, not Agent capability changes.

## Reproducible checks

`tests/test_external_dataset_contracts.py` protects four boundaries with
synthetic tasks:

- runtime input discovery excludes Gold and evaluators;
- public payload construction excludes reference/oracle metadata;
- a scorer-compatible SheetRM validity evaluator passes a semantically unchanged
  but openable workbook;
- Finch tasks without `gt.xlsx` are unscored.
