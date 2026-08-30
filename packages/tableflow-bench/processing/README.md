# Processing SpreadsheetBench 2 Evaluation

This directory contains an independent module-level evaluation for:

- Our Processing SDK
- Claude Code headless mode
- Codex CLI headless mode

At runtime the runner reads the released `instance_template` directly from
`SWE-agent/config/spreadsheet.yaml` or `visualisation.yaml` and only substitutes `instruction`, `spreadsheet_path`, and `output_path`. Claude Code and Codex receive that released CLI-agent prompt and its `view_xlsx` / `submit` tools.
Our backend is evaluated at the public Processing module boundary instead: the adapter passes the exact released business `instruction` as `ProcessingTask.task_objective` and lets the SDK use its native tools. The full CLI prompt is neither written into the Our workspace nor transported to the SDK process. All backends share the same model id, business instruction, input workbook, output contract, timeout, and task selection. Gold workbooks, answer ranges, and evaluators are used only after generation; native system prompts and tools remain part of the systems being compared.

The runner also reads the released `agent.model.per_instance_call_limit` and
enforces it at the provider transport boundary. In the released configs this is 50 model requests per task. Claude Code and Our use a loopback-only pass-through counter; Codex applies the same limit in its Responses-to-Chat bridge. A 51st request is rejected locally and never reaches the paid gateway. The actual call count, limit status, and transport-level usage are retained in each attempt.

For Our, SDK traces and intermediate candidates stay in a private task-local
runtime directory. The adapter publishes only the SDK's explicit
`selected_artifacts` result, validates it as a workbook, and copies it to the
official `<source_id>_output.xlsx` path. The legacy attempt-directory scan is a
compatibility fallback, not the primary selection rule. This keeps candidate
filenames and deep Windows paths from changing what the official scorer sees.

## Environment

Fill the repository-root `config.local.py` file:

```python
import os

os.environ["TABLEFLOW_BENCH_BASE_URL"] = "https://your-gateway.example"
os.environ["TABLEFLOW_BENCH_API_KEY"] = "..."
```

The project-standard loader executes this private file before parsing the CLI
command. Secrets are never written to manifests or invocation logs.

The official Visualization score requires its own GLM-4.6V judge credential.
Add the following only when scoring the 24 visualization tasks:

```python
import os

os.environ["TABLEFLOW_BENCH_VLM_API_KEY"] = "..."
os.environ["TABLEFLOW_BENCH_VLM_BASE_URL"] = "https://open.bigmodel.cn/api/paas/v4"
os.environ["TABLEFLOW_BENCH_VLM_MODEL"] = "glm-4.6v"
```

## Validate and preflight

```powershell
tableflow-processing-bench inspect `
  --data-root C:\path\to\SpreadsheetBench-2

tableflow-processing-bench preflight `
  --backend all `
  --model claude-sonnet-5 `
  --output runs\spreadsheetbench2\preflight.json
```

`--data-root` accepts either the SpreadsheetBench 2 repository root or its
`data` directory.

Preflight requires an exact model-list match, Anthropic Messages support for Our
and Claude Code, Chat Completions streaming support for Codex, and a real Claude
Code request. Provider model fields are checked when present; Claude Code's
`<synthetic>` stream marker (and a response that exposes no provider model field)
is recorded as unverifiable metadata rather than treated as a mismatch. Genuine
observed model mismatches still fail preflight. Claude Code must be >= 2.1.220,
and Codex CLI >= 0.147.0.

Codex 0.149 requires the Responses wire protocol. When the configured gateway
offers Chat Completions but not Responses, the adapter starts a loopback-only
protocol bridge for that Codex process; model, prompt, tools, and usage remain
on the configured gateway.

Codex runs non-interactively with approvals and its OS sandbox disabled. The
runner supplies a fresh per-task workspace and a workspace-only public prompt;
use this mode only on a trusted benchmark host and trusted input workbooks.

## One-task smoke test

```powershell
tableflow-processing-bench run `
  --backend all `
  --model claude-sonnet-5 `
  --task Template/06_05 `
  --run-id smoke-template-06_05
```

No implicit full run is allowed. A caller must pass `--task`, `--limit`, or
`--all-tasks` so an accidental command cannot spend 321 tasks of API budget.

## Run status versus paper failure

Runner status is deliberately separate from benchmark correctness:

- `completed` means a readable workbook was produced; only the official
  evaluator can decide whether it is correct.
- `agent_failure` means a valid episode ended without a scorable workbook. It
  remains in the benchmark denominator and receives paper score 0.
- `infra_failure` means the episode was invalidated by provider or host
  interruption. It must be rerun and is never silently converted to score 0.

The paper's trajectory taxonomy is retained separately: Task Misunderstanding,
Insufficient Inspection, Wrong Target Selection, Turn Limit Exceeded,
Format/Output Error, and Other. Runtime evidence deterministically assigns the
turn-limit and invalid-output cases; content failures are classified only after
official scoring and trajectory review. Provider quota/authentication failures
are not members of the paper taxonomy. The score command refuses to run while
selected tasks are unattempted, infrastructure-interrupted, or missing a
previously completed artifact.

## Score and report

```powershell
tableflow-processing-bench score `
  --backend all `
  --run-root runs\spreadsheetbench2\smoke-template-06_05

tableflow-processing-bench report `
  --run-root runs\spreadsheetbench2\smoke-template-06_05 `
  --output runs\spreadsheetbench2\smoke-template-06_05\PROCESSING_EVALUATION_REPORT.md
```

Formula caches are refreshed with desktop Excel before the official value-based
score. Only non-visual outputs are opened during this step. Refresh failures stop
scoring instead of silently producing invalid zero scores. Complete categories
run the released evaluator file unchanged; subsets call its per-task function.
Visualization tasks run the released VLM checklist script with the paper's
GLM-4.6V judge and retain its raw JSON report.

## Formal run

Use a fresh run id and an explicit task scope. For all 321 tasks:

```powershell
tableflow-processing-bench run `
  --backend all `
  --model claude-sonnet-5 `
  --all-tasks `
  --run-id formal-processing-v1
```

Authentication and quota failures trip a backend-wide circuit breaker instead
of consuming the remaining task queue. After fixing the credential or quota,
rerun the same command. The manifest contract is verified, completed and valid
agent-failure tasks remain terminal, and only infrastructure-interrupted or
previously unattempted tasks are scheduled:

```powershell
tableflow-processing-bench run `
  --backend all `
  --model claude-sonnet-5 `
  --all-tasks `
  --run-id formal-processing-v1
```

Use `--no-resume` when an existing backend directory should be rejected rather
than resumed. In single-worker mode, tasks are scheduled strictly one at a time,
so a provider halt is observed before another paid task starts. With multiple
workers, already-started tasks are allowed to finish, while queued tasks are
cancelled after the halt is observed.

The report's paper metrics are:

- `Modification`: per-task target-cell match rate, averaged over all 297
  non-visual tasks.
- `Accuracy`: exact task success for non-visual tasks.
- `Visualization Acc`: average expert-checklist pass rate over 24 tasks.
- `Overall Acc`: when Visualization is scored, the task-count-weighted
  combination of non-visual exact success and visualization checklist pass
  rate. Until then it is reported for the 297 non-visual tasks only and is
  labelled accordingly.

`regression_accuracy` and the visualization `score > 0.7` pass rate are retained
as diagnostics, not substituted for the paper's headline metrics.

Dataset files, generated workbooks, trajectories, generated result reports, API
keys, and `runs/` are not part of the code submission.

## Tests

From the repository root:

```powershell
python -m unittest discover `
  -s packages/tableflow-bench/processing/tests `
  -p "test_*.py" `
  -v
```
