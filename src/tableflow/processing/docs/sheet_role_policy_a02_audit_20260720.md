# A-02 Workbook Sheet-Role Isolation Audit

## Scope

The scan read only public runtime workbooks under each task's `raw` directory. It opened `xl/workbook.xml` from each OOXML archive and collected sheet names; it did not open evaluator files, gold workbooks, scorer metadata, or generated outputs.

| Dataset | Public workbooks | Sheet occurrences | Unique sheet names | Read errors | Current policy hits |
| --- | ---: | ---: | ---: | ---: | ---: |
| Finch | 150 | 869 | 474 | 0 | 0 |
| SheetRM | 180 | 599 | 70 | 0 | 0 |
| SpreadsheetBench-v2 | 321 | 3,745 | 451 | 0 | 0 |
| Total | 651 | 5,213 | - | 0 | 0 |

Finch has 172 task directories, but only 150 public `raw` inputs use the supported OOXML workbook formats. The scan count therefore covers every public OOXML workbook in the requested dataset roots.

## False-Positive Check

The only sheet name containing `reference`, `sample`, or `example` was `Numbering Reference`, found in seven SheetRM workbooks (`T001` through `T007`). It appears beside `Order Details` and `Statistical Report` and is a real lookup sheet. The policy matches normalized full role names, not substrings, so all seven occurrences remain ordinary source sheets.

Bare generic names `Reference`, `Sample`, `Samples`, `Example`, and `Examples` are fail-closed template-like roles by default. A generic name is restored to an accessible source role only when public task text explicitly designates that exact sheet as a source, input, lookup, mapping, reference, or data sheet. The resolved role is written into the runtime isolation report and reused by MCP workbook tools.

Strong answer-like names such as `Expected`, `Answer`, `Solution`, `Gold`, and `Ground Truth` never receive this override. Publicly naming one as a source or target still leaves its staged values masked.

## Runtime Boundary

- Role-sensitive values are removed from the staged workbook before profiling, prompt construction, MCP startup, incremental planning, or generated Python execution.
- Answer-like formulas are removed. Template/example formulas become inert `=NA()` location markers; the report exposes only literal-free formula shapes.
- Comments, hyperlinks, tables, conditional-formatting rules, data validations, isolated drawings, linked charts, and related defined names are removed when they could carry isolated content.
- Existing external profiles are ignored whenever a staged workbook contains an isolated role, preventing a precomputed preview from reintroducing values.
- Unsupported legacy workbook formats fail closed and their copied bytes are deleted from the workspace before any model call.
- Each run writes `sheet_role_isolation_report.json`, based only on public sheet names and public task text.

## Residual Risk

- A legitimate source sheet named exactly `Solution`, `Gold`, or another strong answer role is intentionally masked. This is the fail-closed boundary; there is no task-text override for strong names.
- A legitimate source sheet named exactly `Reference`, `Sample`, or `Example` remains masked if the public task does not identify it as a source role. The trace reports this decision so the task can be corrected without silently exposing values.
- Localized or unusual answer-sheet aliases outside the normalized policy vocabulary can be false negatives. New aliases should be added only as general role terms and checked against the same public sheet-name corpus.

## Verification

- A-02 focused tests: 10 passed.
- Tracked repository tests excluding one historical test with a missing untracked dependency: 360 passed, 1 pre-existing failure.
- The same failing semantic-risk test fails unchanged in a clean worktree at the branch base.
- `compileall`, finalizer namespace import, and `git diff --check` pass.
