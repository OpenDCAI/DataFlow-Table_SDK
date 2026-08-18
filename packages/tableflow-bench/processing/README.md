# Processing SpreadsheetBench 2 Evaluation

This package evaluates the Processing module against SpreadsheetBench 2 with a
single public-task contract across three backends:

- `our`: `tableflow.processing.ProcessingClaudeSDKEntry`
- `claude_code`: Claude Code in headless JSON-stream mode
- `codex`: Codex CLI in headless JSONL mode

The runtime workspace contains only `raw/input.xlsx`, `raw/instruction.txt`, and
a public path manifest. Gold workbooks, `answer_position`, visualization rubrics,
and the official evaluator remain outside the agent workspace.

## Reproducible run

```powershell
$env:TABLEFLOW_BENCH_BASE_URL="http://127.0.0.1:13000"
$env:TABLEFLOW_BENCH_API_KEY="<key>"

tableflow-processing-bench inspect `
  --dataset-root C:\path\to\spreadsheetbench-v2

tableflow-processing-bench preflight `
  --model openai/gpt-oss-120b `
  --output runs\spreadsheetbench2\preflight.json

tableflow-processing-bench run `
  --dataset-root C:\path\to\spreadsheetbench-v2 `
  --output-root runs\spreadsheetbench2 `
  --backend all `
  --model openai/gpt-oss-120b `
  --stream-bridge `
  --workers 10 `
  --max-infra-attempts 10

tableflow-processing-bench score `
  --dataset-root C:\path\to\spreadsheetbench-v2 `
  --official-repo C:\path\to\SpreadsheetBench-2 `
  --run-root runs\spreadsheetbench2 `
  --backend all `
  --recalculate

tableflow-processing-bench report `
  --run-root runs\spreadsheetbench2 `
  --output runs\spreadsheetbench2\PROCESSING_EVALUATION_REPORT.md
```

For a three-category smoke test, repeat `--task` on both generation and scoring:

```powershell
tableflow-processing-bench run `
  --dataset-root C:\path\to\spreadsheetbench-v2 `
  --output-root runs\spreadsheetbench2-smoke `
  --backend our `
  --model openai/gpt-oss-120b `
  --workers 3 `
  --task Debugging/01_09 `
  --task Financial_Model/02_01 `
  --task Template/01_02

tableflow-processing-bench score `
  --dataset-root C:\path\to\spreadsheetbench-v2 `
  --official-repo C:\path\to\SpreadsheetBench-2 `
  --run-root runs\spreadsheetbench2-smoke `
  --backend our `
  --task Debugging/01_09 `
  --task Financial_Model/02_01 `
  --task Template/01_02
```

Selected task UIDs are recorded in the run manifest so sampled scoring never
counts unselected dataset rows as missing outputs.

Infrastructure failures are retried up to the configured limit. A normal agent
completion with a missing or incorrect workbook is not resampled. This keeps the
reported result a one-pass model result while preventing transient provider
failures from being counted as task errors.

`--stream-bridge` is a transport compatibility option for providers that support
non-stream Responses/Messages but return empty upstream streams. It sends the same
request non-streaming and emits the protocol's standard SSE events locally. It does
not alter prompts, tool calls, tool results, or workbook artifacts, and the run
manifest records its use.

The non-visual score uses the upstream SpreadsheetBench 2 evaluator unchanged.
The report records its Git commit and SHA-256. Visualization requires the upstream
VLM checklist evaluator and a vision-capable evaluator model.

Generated workbooks, task data, trajectories, API keys, and reports under `runs/`
are intentionally excluded from the PR.
