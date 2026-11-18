# DataSpace × TableFlow benchmark pipeline

Evaluate the unified DataFlow system against external agent baselines on the
[DataSpace](https://github.com/HKUSTDial/DataSpace) benchmark (60 public-reference
tasks with ground truth).

**Systems:** ours (router + stages), Claude Code, Codex, MetaGPT, DeepAnalysis,
Mini-SWE-Agent. Each task records official accuracy, productive time (excluding
API retries), p95, input/output and cache tokens, and cost. Infrastructure errors
are retried; quota/auth/missing-model-channel errors are never scored as wrong
answers.

## Quick start

```bash
pip install -e . && pip install -e packages/tableflow-bench
export DS_GATEWAY_BASE_URL="<gateway base URL>"
export DS_GATEWAY_API_KEY="<gateway key>"
export DS_MODEL="claude-sonnet-5"          # or the gateway's exact alias
export DS_BENCHMARK_ROOT="/path/to/DataSpace-Benchmark"

python run_eval.py smoke --systems ours,metagpt,deepanalyze,miniswe
python run_eval.py run --systems ours,claude-code,codex,metagpt,deepanalyze,miniswe \
  --num-tasks 60 --seed 20261007 --concurrency 4 --run-root runs/dataspace
python run_eval.py report --run-root runs/dataspace
```

The three external Python systems use separate environments; override defaults
with `DS_METAGPT_PYTHON`, `DS_DEEPANALYZE_PYTHON`, and `DS_MINISWE_PYTHON`.
Orchestration lives in `runs/scripts/` (`external_ablation_run.py`,
`multimodel_baselines_run.py`, `status_report.py`, `quota_check.py`); code there
is tracked, run artifacts are gitignored.

## Latest results

60 tasks, claude-sonnet-5 family; cost basis $3/M input, $15/M output
(cache read $0.30/M, write $3.75/M); time is productive mean / p95.

**System-layer ablations (ours)**

| variant | accuracy | mean / p95 (s) | cost |
|---|---:|---:|---:|
| Full (contract + self-check + stages) | **60.0%** | 511.8 / 1452.6 | $365.59 |
| w/o semantic self-check | 51.7% | 335.8 / 916.4 | $276.12 |
| w/o all delivery verification | 33.3% | 272.4 / 688.9 | $202.50 |
| w/o stage composition* | 61.7% | 237.2 / 567.7 | $52.80 |

\* no-stages used a gateway model alias + native prompt caching; other rows used
a different model id without cache, so its +1.7pp is not directly comparable.

**External baselines**

| system | accuracy | mean / p95 (s) | cost |
|---|---:|---:|---:|
| Mini-SWE-Agent | 30.0% | 230.6 / 1136.5 | $210.78 |
| DeepAnalysis | 23.3% | 160.6 / 406.3 | $22.16 |
| MetaGPT (finalizer + contract repair) | 3.3% | 206.8 / 532.2 | $17.38 |

MetalGPT without the finalizer produced almost no `prediction.csv`; DeepAnalysis's
earlier 1.7% run was invalidated by 53/60 gateway 400s. Reference 3×3 matrix:
codex 40.0%, Claude Code 30.0%, ours 58.3% (different campaign).

## Notes

- `runs/new-eval`, `runs/matrix`, reports, and predictions are gitignored; only
  code under `runs/scripts/` is tracked.
- `DS_GATEWAY_MODE=openai` uses the local OpenAI-compatible proxy (no Anthropic
  `cache_control`); `anthropic` uses the gateway's native `/v1/messages` when the
  model channel supports it.
- MetaGPT/DeepAnalysis are compared with their deliverable-enforcement harnesses
  documented above; the four business modules are unchanged.
