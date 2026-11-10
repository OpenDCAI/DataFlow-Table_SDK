# Processing evaluation

This directory contains evaluation source, CLI adapters, tests and reproduction
commands in this directory. The runner calls the public Processing SDK; it does
not carry a second implementation. Dataset files, credentials, generated answers
and experiment results remain external.

SB2 and SheetCopilot generation, official scoring and reports are implemented.
CITBench includes release inspection and a four-task diagnostic pilot, explicitly
distinct from its paper's frozen full evaluation.

## Setup

Run from the repository root with Python 3.12 on Windows and desktop Excel:

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install -e .
python -m pip install -e packages/tableflow-bench
python -m pip install -r packages/tableflow-bench/processing/requirements.txt
```

Processing requires Python 3.11+. The verified dependency constraints are in
`packages/tableflow-bench/processing/constraints-windows-py312.txt`; append `-c`
and that path to the install commands to reproduce the checked environment.
Do not apply Windows constraints as a cross-platform lock. Excel execution,
formula refresh and chart export require an interactive Windows user session.

Install Claude Code >=2.1.220 and Codex >=0.147.0 separately. Record the actual
CLI versions; historical reproduction requires the versions from that run's
manifest. Codex needs its native model catalog: initialize it once or provide
`TABLEFLOW_BENCH_CODEX_MODEL_CATALOG`. Native instruction hashes are recorded.

Acquire the hash-pinned official code, then obtain datasets separately:

```powershell
python -m tableflow_bench.processing.official_assets --root packages/tableflow-bench/processing/data/third_party
python -m tableflow_bench.processing.official_assets --root packages/tableflow-bench/processing/data/third_party --verify
```

- [SpreadsheetBench 2](https://huggingface.co/datasets/KAKA22/SpreadsheetBench-v2):
  place its four category folders in `packages/tableflow-bench/processing/data/third_party/spreadsheetbench2/data/`.
- [SheetCopilot](https://github.com/BraveGroup/SheetCopilot): place `dataset.xlsx`,
  `task_sheets/` and the chosen `task_sheet_answers*/` under
  `packages/tableflow-bench/processing/data/third_party/sheetcopilot/dataset/`.

The asset command downloads code only, checks revision/SHA-256 and rejects
modified existing files. `--verify` is offline. Only selected inputs enter model
workspaces; gold answers, answer ranges and evaluator files remain outside.

## Provider and accounting

```powershell
$env:TABLEFLOW_BENCH_BASE_URL = 'https://your-provider.example/v1'
$env:TABLEFLOW_BENCH_API_KEY = '<provider key>'
$env:TABLEFLOW_BENCH_AUTO_PROXY = '0'
$env:TABLEFLOW_BENCH_VLM_API_KEY = '<judge key>'
$env:TABLEFLOW_BENCH_VLM_MODEL = 'glm-4.6v'
```

Our supports `--our-protocol anthropic_messages`, `openai_chat` and
`openai_responses`. CC uses Messages, optionally bridged to Chat; Codex uses
Responses, optionally bridged to Chat. Preserve and report the physical protocol,
reasoning settings, output capacity, model and source hashes. The opt-in
`TABLEFLOW_BENCH_API_PROFILE=chat_no_explicit_reasoning` is a different experimental
setting from thinking-enabled runs. Preflight sends paid probes and checks
Messages for Our/CC and Chat for Codex; scoped Chat-only runs can use
`--skip-preflight`. Configure an explicit process proxy when needed.

Our requires paid admission and four provider-specific rates per million tokens.
Its SQLite cap is cumulative and concurrent for Our; it does not debit peer
calls. The runner's `--cost-cap` guards persisted attempt costs with a reserve,
not per-request shared three-agent spending. Confirmed costs, unknown costs and
in-flight reservations remain distinct. All example rates/caps below must be
replaced with the intended tariff and authorization. Judge fees are separate.

## SpreadsheetBench 2

```powershell
python -m tableflow_bench.processing inspect --data-root packages/tableflow-bench/processing/data/third_party/spreadsheetbench2/data

python -m tableflow_bench.processing run --backend all --model '<model>' --all-tasks `
  --data-root packages/tableflow-bench/processing/data/third_party/spreadsheetbench2/data `
  --output-root runs/spreadsheetbench --run-id comparison-run1 `
  --workers 8 --timeout-sec 3600 --context-window 200000 --skip-preflight `
  --allow-paid --our-protocol openai_chat `
  --budget-ledger runs/spreadsheetbench/comparison-run1/our-credits.sqlite `
  --max-total-credits 100 --credit-rates 1 4 0.02 1

python -m tableflow_bench.processing score --backend all --workers 4 `
  --data-root packages/tableflow-bench/processing/data/third_party/spreadsheetbench2/data `
  --official-repo packages/tableflow-bench/processing/data/third_party/spreadsheetbench2 `
  --run-root runs/spreadsheetbench/comparison-run1

python -m tableflow_bench.processing report --run-root runs/spreadsheetbench/comparison-run1 `
  --output runs/spreadsheetbench/comparison-run1/report.md
```

For a smoke run, replace `--all-tasks` with `--task Template/06_05` and use a fresh
run id. Repeat with fresh run ids and ledgers for Run2/Run3. Repeating the same
command resumes its manifest; completed and genuine agent-failure episodes remain
terminal. Native recovery requires a valid original checkpoint and preserves
consumed calls, costs and cleanup evidence. Missing state must not silently become
a new paid session. Resume and scoring operate in the original run directory.

All agents share the selected business instruction, input, model, timeout and
output requirement. Our receives the instruction through `ProcessingTask` and
uses its own tools. CC/Codex receive the released SB2 CLI prompt and tools. The
official YAML supplies the cumulative request limit (50 by default); transport
admission blocks excess requests before sending them. Gold metadata is used
only after generation. Agent-native prompts and tools are part of the comparison.

## SheetCopilot

Configure Our's operator settings before running SheetCopilot or the CITBench
pilot; task text cannot authorize spending:

```powershell
$env:DF_PROCESSING_ALLOW_PAID = '1'
$env:DF_PROCESSING_SWE_PROVIDER_PROTOCOL = 'openai_chat'
$env:DF_PROCESSING_BUDGET_LEDGER = 'runs/our-evaluation-credits.sqlite'
$env:DF_PROCESSING_MAX_TOTAL_CREDITS = '100'
$env:DF_PROCESSING_CREDIT_RATES = '[1,4,0.02,1]'
$env:DF_PROCESSING_PRECISE_QUERIES = '0'

python -m tableflow_bench.processing.sheetcopilot_cli inspect --data-root packages/tableflow-bench/processing/data/third_party/sheetcopilot
python -m tableflow_bench.processing.sheetcopilot_cli run --data-root packages/tableflow-bench/processing/data/third_party/sheetcopilot `
  --all-backends --model '<model>' --scope processing --repeats 3 --workers 4 `
  --run-id comparison --output-root runs/sheetcopilot --execute
python -m tableflow_bench.processing.sheetcopilot_cli score --data-root packages/tableflow-bench/processing/data/third_party/sheetcopilot `
  --official-repo packages/tableflow-bench/processing/data/third_party/sheetcopilot --all-backends --model '<model>' `
  --run-root runs/sheetcopilot/comparison --gt-version v2
```

Without `--execute`, generation commands produce a zero-request plan. Each
backend/model/source condition is separate. `--model` accepts provider IDs;
`--all-models` selects the historical comparison list. GT-v1 and GT-v2 scores
are distinct. New independent budgets use new ledgers; resumed runs retain costs.

## CITBench diagnostic pilot

The pilot constructs four deterministic tasks from released CITBench source
tables. Its manifest marks them as non-paper-comparable. Source tables alone are
not the complete frozen paper release.

```powershell
python -m tableflow_bench.processing.citbench_cli --data-root packages/tableflow-bench/processing/data/third_party/citbench
python -m tableflow_bench.processing.citbench_pilot_cli build --source-root packages/tableflow-bench/processing/data/third_party/citbench `
  --dataset-root runs/citbench/dataset
python -m tableflow_bench.processing.citbench_pilot_cli plan --dataset-root runs/citbench/dataset `
  --backend our --model '<model>' --all-tasks --run-id diagnostic
python -m tableflow_bench.processing.citbench_pilot_cli run --dataset-root runs/citbench/dataset `
  --backend our --model '<model>' --all-tasks --run-id diagnostic --execute
python -m tableflow_bench.processing.citbench_pilot_cli score --dataset-root runs/citbench/dataset `
  --backend our --model '<model>' --run-root runs/citbench/experiments/diagnostic
```

Defaults follow the working directory or `TABLEFLOW_BENCH_PROJECT_ROOT`.
`TABLEFLOW_BENCH_CITBENCH_ROOT` and `TABLEFLOW_BENCH_CITBENCH_DATA_ROOT` override
the source and generated-dataset locations.

## Scoring and offline checks

`completed` means a readable delivered artifact; official scoring determines
correctness. Genuine `agent_failure` remains in the denominator with zero score.
Provider/host interruptions and failed formula refresh are infrastructure-unknown,
not model zeros. Preserve their records for diagnosis and safe continuation.
Scoring uses copies, reuses successful checkpoints and leaves originals unchanged.
Non-visual scoring uses the released evaluator; visualization uses its official
GLM-4.6V checklist. The full SB2 split is 297 non-visual and 24 visual tasks.

Reports distinguish non-visual exact accuracy, target-cell Modification,
Regression, visual checklist accuracy and their task-weighted overall accuracy.
State denominators and missing coverage. Time includes Excel execution; subtract
only measured waiting components. Missing timers remain unknown. Partial pools
and mixed provider/source results retain those labels.

```powershell
python -m pytest packages/tableflow-bench/processing/tests `
  -m 'not integration and not dataset' -q
python packages/tableflow-bench/processing/export_prompts.py --output packages/tableflow-bench/processing/contracts/model-surface.json --check
```

Offline tests use local fixtures and mocked providers. Integration-marked tests
need dedicated Excel/CLI hosts. Optional public-input replay is enabled with
`TABLEFLOW_TEST_SB2_DATA_ROOT` and
`python -m pytest packages/tableflow-bench/processing/tests/test_reader_dataset_replay.py -q`.

## Third-party sources

The repository license covers our SDK and adapters. Official benchmark programs
retain their own license boundaries; [upstream-lock.json](src/processing/upstream-lock.json)
records revisions and file hashes. The acquisition command does not rewrite them.

| Source | Handling |
| --- | --- |
| [SWE-agent](https://github.com/SWE-agent/SWE-agent) | Processing adapts the execution loop and message/tool handling; the original MIT notice is retained in `src/tableflow/processing/LICENSE.swe-agent`. |
| [SpreadsheetBench 2](https://github.com/RUCKBReasoning/SpreadsheetBench-2) | Locked checkout has no root code-license declaration; required code is acquired from upstream. The dataset's MIT label is not asserted as a license for all repository code. |
| [SheetCopilot](https://github.com/BraveGroup/SheetCopilot) | GPL-3.0; acquisition retains its license beside the external comparators. |
| Claude Code / Codex | Installed independently under upstream licenses; native instruction hashes and versions are recorded. |
