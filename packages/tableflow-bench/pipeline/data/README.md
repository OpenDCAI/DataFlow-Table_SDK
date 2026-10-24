# pipeline/data

The DataSpace-Benchmark itself is **not committed** to this repository. This
directory only contains the code that downloads and validates it.

## Layout

- `download_dataspace.py` — downloads the pinned archive, verifies its
  SHA-256, and unpacks it.

## Download

The archive URL is provisioned externally (not committed here):

```bash
python packages/tableflow-bench/pipeline/data/download_dataspace.py \
  --url https://<provisioned-host>/DataSpace-Benchmark.zip
```

or set `DS_DATASPACE_URL` instead of `--url`. The script verifies the archive
against the pinned SHA-256 (`68f221fa…a560af`) and requires `input/` in the
unpacked root.

## Pointing the pipeline at the data

`run_eval.py` resolves the benchmark root in this order:

1. `DS_BENCHMARK_ROOT` environment variable,
2. `--benchmark-root` CLI argument,
3. `pipeline/data/DataSpace-Benchmark` (the default download location).

The data may live anywhere (for example, outside this repository); point
`DS_BENCHMARK_ROOT` or `--benchmark-root` at the unpacked
`DataSpace-Benchmark/` directory.

Other benchmarks (DABench, T2RBench, VisEval, PlotCraft) are fetched by
`packages/tableflow-bench/scripts/download_benchmarks.py` and
`download_plotcraft_data.py`.
