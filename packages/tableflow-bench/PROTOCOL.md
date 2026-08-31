# Analysis and Visualization Evaluation Protocol

## Matrix

- Agents: Our SDK, Claude Code, Codex.
- Models: `claude-sonnet-5`, `gpt-5.6-terra`, `deepseek-v4-flash`.
- Analysis: DABench 257; T2RBench deterministic sample 300.
- Visualization: VisEval deterministic sample 300; PLOTCRAFT deterministic
  difficulty-balanced sample 300.
- Each task/model/agent pair has three valid trials. API failures are recorded
  in `attempts.jsonl`, retried, and excluded from the three trials.
- Analysis and visualization runners invoke only the target module. They never
  run the full TableFlow pipeline.

The complete matrix contains 36 jobs, 10,413 task/model/agent combinations,
and 31,239 valid task trials before API retries.

## Headless Agents

Our SDK calls the public module entry point directly. Claude Code runs with
`-p --bare`, read-only tool permissions, and write/network tools disabled.
Codex runs with `exec --ephemeral --ignore-user-config` in a per-task isolated
directory. The host kernel disables unprivileged user namespaces, so Codex
uses `danger-full-access`; prompts still prohibit writes and network access.

## Sampling

T2RBench release metadata has 386 records, while the pinned extracted release
contains inputs for 324. Missing-input records are written to
`excluded_missing_inputs.jsonl`; the 300-task sample is language-proportional
within the runnable pool and deterministic at seed `20260813`.

VisEval selects 150 single-table and 150 multiple-table tasks at seed
`20260813`. PLOTCRAFT selects 100 simple, 100 middle, and 100 hard tasks at seed
`20260829`. The official PLOTCRAFT archive omits most inputs, so the data script
downloads task-named files only from each official Kaggle URL and excludes
dataset archives over 50 MB. This creates a reproducible runnable subset but
is a disclosed availability/size bias relative to all 491 task files.

PLOTCRAFT generation prompts include a bounded structural preview. Very wide
tables omit inline rows and keep the complete files available in the isolated
task directory. Generated chart artifacts are preserved byte-for-byte; only
the copy transported to the visual judge is proportionally downscaled when a
pathological canvas exceeds 4096 pixels on one side or 16 million pixels.

The formal matrix started at task concurrency 4. Resumable long-tail retries
used task concurrency 12 with the same samples and task/trial keys; completed
results were retained rather than rerun.

## Accounting

Every result row includes task id, trial index, model, prompt hash, latency,
normalized usage, comparable cost, failure type, score fields, and artifact
paths. Summaries contain per-trial aggregates plus mean, minimum, maximum, and
max-minus-min range.

Comparable cost uses one configurable rate card rather than mixing vendor
reported cost semantics:

`(input*input_rate + output*output_rate + cache_read*cache_read_rate + cache_write*cache_write_rate) / 1,000,000`

Gateway-reported cost remains in a separate diagnostic field. PLOTCRAFT cost
is generation cost plus the fixed Sonnet visual-judge cost.
