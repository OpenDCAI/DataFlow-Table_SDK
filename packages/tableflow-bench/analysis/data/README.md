# External datasets for analysis benchmarks go here. Not shipped in this repo.

Pinned sources: DABench `b455d578e30fee513abd79936cbdf7a6de026cb5` (257
tasks) and TeleTableBench `c68eff25ed64b91e17ed7a8aed8be88f3adc1562`
(386 metadata records: 261 zh, 125 en). The extracted fixed release has table
inputs for 324 records; the runner records exclusions and samples 300 from the
runnable pool. Download with:

`python packages/tableflow-bench/scripts/download_benchmarks.py --analysis`
