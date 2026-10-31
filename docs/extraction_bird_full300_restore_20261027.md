# BIRD-Interact fixed-300 comparison restoration

## Latest Resolution: Full Scoring Data Recovered

The missing-data issue below is resolved. A public copy was found in
`DeHsc0/QueryAI` at pinned commit `715285aea9222c38cafcb3dd2e7acf70118d9cb8`:

- `packages/evals/dataset/bird_interact_gt_kg_testcases_1008.txt`
- `packages/evals/dataset/bird_interact_data_with_gt.txt`

The `.txt` files contain JSONL. The original extension-based `.jsonl` search
missed them. The GT copy has all 300 required task IDs, 300 nonempty reference
SQL entries, 300 follow-up solutions and 105 nonempty custom-test entries.
Query tasks legitimately use the official default comparator without custom
test functions; non-query tasks must retain their custom tests.

The downloaded GT hash is
`13449a905302a13dd8702c0deb094c98d0ea179aadb3c98cb73a443913ee3860`.
Lossless JSON serialization with ASCII escaping restores the exact original
file hash recorded by the actual 2026-08-10 integrity-check tool output:
`92ead9c644d73d381f5b354bc11d7b6f59fcfa91e1baec3ea0fd1e3f26915762`.
This is stronger evidence than a matching name or task count: the restored
sidecar bytes reproduce the independently recorded historical fingerprint.
The independently generated combined data also equals the published combined
mirror as parsed JSON, while preserving every original public question.

Restored local files and provenance are under
`runs/bird_interact_20261027/restored_scoring_historical_exact_r2/`.
The scoring input is `bird_interact_with_gt.jsonl` in that directory.
The original raw download is retained separately. These files remain gitignored;
no downloaded SQL or Python test case was executed during restoration.
No email was sent and no paid model calls were made. Relevant tests: 155 passed.
The earlier `restored_scoring_mirror_1008_r1` report reflects the raw UTF-8
serialization before historical byte reconstruction and is not overwritten.

Public-source audit: 181 official GitHub commits, 22 Hugging Face commits
(five distinct public JSONL blobs), 32 related repository trees, official
release metadata and a 29,986,540-byte official database ZIP were inspected.
A separate public 270-task GT copy was found in `AliRazghandi/BIRD-Interact`,
but was not used to synthesize the missing 30 answers. The full 300-task
restoration comes solely from the hash-verified 1008 copy above.
The audit script now considers GT-named `.txt` files as well as `.jsonl`.

**Evaluation is not yet running.** The data gate is now satisfied; the Docker
startup issue and database/scorer runtime gates still need to pass. The frozen
600-job preparation manifest remains unchanged. The following sections preserve
the earlier investigation and should not be read as the current data status.

## Scope

The user selected one full old/new Our comparison: 300 fixed a-interact tasks
per arm, 600 backend-task runs. This is not a repetition of the 33-question
BIRD-SQL diagnostic, not three replicates, and not a new three-agent benchmark.
The control uses the same saved 52-profile source as the SQLite comparison;
the treatment freezes current Extraction source. Both use the same current
core and harness. Historical answers must not be merged into either arm.

Frozen preparation directory:
`runs/bird_interact_20261027/source_pair_full300_r1`.
The plan is **prepared, not launched**. No model calls were made during recovery.
The four-worker setting is an admission target, not evidence of four live workers.
Step/time limits and account gates must be validated and recorded before launch.

## Original task identity recovered

The checked-out public JSONL has exactly 300 rows and SHA-256
`5626b6fd46df4828a3738d6bf9611198f5b48de1f840db415e274e1089872796`,
matching the original `bird_interact_lite_exp_a300_seed20260823.json` manifest.
The separately downloaded LF-only copy has a different byte hash solely because
of line endings. Earlier statements that a hash mismatch alone implied uncertain
historical question wording were too conservative; the checked-out bytes match.

## What is missing

The historical remote archive at commit
`4188f1fa363fa3dfd8a6365337a1c4e8588a227a` retains the preflight at
`packages/tableflow-bench/extraction/results/bird_zcloud_claude_sonnet_fair_r2_h300_20261001/preflight_our_claude-sonnet-5.json`.
It explicitly reports loading 300 rows from the old local
`packages/tableflow-bench/extraction/data/bird-interact-lite/bird_interact_with_gt.jsonl`
and passing the ground-truth check. The archive intentionally excludes datasets.
This proves local scoring input existed then; it does not establish whether
it was originally obtained by email, another download, or team transfer.

The currently restored official public data has no usable solution SQL/test
cases. No old combined scoring file was found in the project tree or Downloads,
and the connected mailbox had no correspondence with the official data address.
The 33-question BIRD-SQL diagnostic did not require this separate file because
its reference SQL was already present in `dev.json`.

### Original import located in compressed conversation evidence

On a subsequent read-only investigation, the original long conversation was
found in a `.jsonl.zst` file; ordinary text search had not inspected its contents.
At 2026-08-10 09:21:46 UTC (17:21 Hong Kong), the user supplied the local file
`C:/Users/Zhu_yehang/Downloads/bird_interact_gt_kg_testcases_1008.jsonl`, together
with a BIRD-team message describing an attached Lite GT/test-case file.
At 09:22:56 UTC, the actual merge command output confirmed loading 300 ground
truth entries and combining 300 entries into `bird_interact_with_gt.jsonl`.
These are original user/tool records, not an inference from a README or filename.

This establishes the original file name and successful local import. It does
**not** establish that the user personally sent an application email, or rule
out a forwarded attachment or a directly downloaded copy. The user explicitly
remembers direct download. Do not tell the user that they necessarily emailed
the authors. No original download URL was located in the inspected snippets.
No replacement data request was sent. The file was not found in the current
Downloads or Codex attachment directories, and the connected Gmail search
did not find the exact attachment or BIRD correspondence.

The narrowly extracted evidence is local-only at
`runs/bird_interact_20261027/original_download_evidence.json`; it does not contain
the original dataset and is not a substitute for recovering it. The inspection
script streams the compressed conversation and redacts likely credentials.

The official ADK source was restored at commit
`451fe2c3518ee1cf908d8139e2913483bd519381`. Its submission evaluator reads
`sol_sql` and `test_cases`; the database alone cannot replace that scoring input.
No application email has been sent without user confirmation.

## Local runtime

The Ubuntu ADK virtual environment remains installed and imports fastapi,
uvicorn, psycopg2, LiteLLM and Google ADK successfully. Docker Desktop still
fails before the engine starts, at its stale AF_UNIX socket endpoints. The
`Docker/run` directory was preserved as `Docker/run.pre-bird-20261027`.
The secrets-engine directory could not be renamed because Windows denied
access; a partial backup directory may exist. No factory reset, volume/image
deletion, WSL unregister, disk deletion, or global configuration change was made.

Before paid evaluation, require the official scoring data, verified database
contents, oracle/scorer checks, source-isolated smoke tests, and complete
per-attempt accounting for both agent and simulator. Neither historical
scores nor zero-filled dashboard rows demonstrate successful recovery.
