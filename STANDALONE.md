# Standalone Usage

This folder bundles the code runtime needed by the SDK processing route:

```text
processing_sdk_cc/
  adapters/
  bench/
  tableagent/
  tableflows/
  experiments/                 # minimal runtime helpers only
  configs/splits/
  tests/
  run_bench.py                 # wrapper for running from this directory
  requirements.txt
```

Benchmark datasets are intentionally not bundled. Pass datasets with
`--input-path` when running a real task:

```powershell
cd C:\Users\56279\Desktop\pku_internship\pku_internship\Dataflow-Table\processing_sdk_cc
python run_bench.py --dataset ritbench --tasks T001 --dry-run
python run_bench.py --dataset ritbench --tasks T001 --input-path C:\path\to\RITBench_sample
```

The module form also works from inside this folder, and from a GitHub checkout
whose directory has a different name, because the lightweight
`processing_sdk_cc/` package shell maps the repository root to the
`processing_sdk_cc` package:

```powershell
python -m processing_sdk_cc.bench.run_bench --dataset ritbench --tasks T001 --dry-run
```

For real SDK runs, set the lab-compatible API environment variables first:

```powershell
$env:DF_API_URL="http://127.0.0.1:18080/v1/messages"
$env:DF_API_KEY="<your-lab-key>"
$env:DF_PROCESSING_SDK_MODEL="claude-sonnet-4-6-thinking"
$env:DF_PROCESSING_SDK_EFFORT="low"
```
