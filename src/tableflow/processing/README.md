# TableFlow Processing

Processing completes table and workbook tasks through the public
`ProcessingClaudeSDKEntry` and `ProcessingTask` API. The caller supplies an
instruction, input files, an output directory, and an output artifact contract.
The runtime returns explicitly selected artifacts and a local execution record.

## Agent workflow

The agent can inspect the input, run Python, inspect saved results, and submit a
candidate. Its core tools are:

- `inspect_table` for exact cells, ranges, formulas, search, dependencies, and
  workbook objects;
- `run_python` in read-only investigation, candidate edit, or explicit finish
  mode;
- `submit_candidate` to deliver an already observed candidate;
- `read_observation` for paged results and `processing_help` for method contracts;
- `recalculate_candidate` when calculated Excel values are needed.

Python remains the general way to investigate and edit files. For operations
that require desktop Excel objects or calculation, Python code may use the
`tableflow_workbook` facade. The facade exposes documented methods for cells,
sheets, formatting, filters, charts, and pivot tables. It is not an openpyxl
Workbook or a raw COM object. The model can request method details when needed.

Each candidate edit starts from staged input copies. The runtime preserves the
candidate and reports execution errors, actual output paths, requested facts,
and bounded workbook differences. A readable file is not automatically a
submission: delivery requires a valid `finish` or `submit_candidate` action.
Submitting a saved candidate does not execute its program again. The runtime
does not treat formula-graph or planning metadata as a business correctness
judge.

## Runtime boundaries

- Input copies and private candidate files are separate from delivered output.
- Read requests identify the workbook, candidate revision, sheet, coordinates,
  availability, and truncation or continuation status. Formula text and cached
  calculated values are separate facts.
- Generated programs execute with bounded file access and report process errors
  to the agent when the error can be traced to that program. Provider, host, and
  Excel failures are recorded separately.
- Basic file readability and preservation checks run before delivery. A
  completed task is not an official benchmark score.
- Desktop Excel support depends on a compatible Windows host with Microsoft
  Excel. Python and openpyxl tasks can run without using Excel automation.

The implementation is under `agents/`, `runtime/`, `sandbox/`, and `tools/`.
For a runnable benchmark adapter, see
`packages/tableflow-bench/processing/README.md` at the repository root.
