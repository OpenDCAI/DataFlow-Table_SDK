# External datasets for visualization benchmarks go here. Not shipped in this repo.

Pinned sources:

- VisEval `e31f904bce65b029d2b5fa0edb3be786a73a5452` (1,150 tasks).
- PLOTCRAFT from Qwen3-Coder
  `33bc6aabd7791ad7b32f7e92104f11f2359ba890` (491 task files).

Download VisEval with:

`python packages/tableflow-bench/scripts/download_benchmarks.py --visualization`

The official PLOTCRAFT task archive contains Kaggle URLs but omits most table
files. After extracting the pinned official task release, download a bounded
runnable subset with:

`python packages/tableflow-bench/scripts/download_plotcraft_data.py --data-root <PlotCraft/data>`

The default excludes Kaggle dataset archives over 50 MB and records every
download, exclusion, unresolved file, and runnable difficulty count in the
ignored `download_manifest.json`.
