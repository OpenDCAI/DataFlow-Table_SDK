# Explicit-model formal-run handoff

This is offline preparation, not evidence that GPT or DeepSeek has been evaluated.
No model call was made while developing or testing this launcher.

## Why a separate launcher

The original formal entry point launches child processes with a module-level Claude
default. Changing only the result directory, gateway group or manifest would not
change that Spider child default. The WSL BIRD service template also contained
Claude literals, although the current protocol sends simulator calls through the
separate Windows host. Fresh preparations now parameterize this template as well.

`experiments/run_our_model_formal.py` is a separate entry point. It leaves the frozen
Claude controller, existing run directories, scoring data and product code intact.
It delegates inference to the same `run_claude_our_formal.worker` after explicitly
binding the requested model in each child process. Agent and simulator configuration
must agree. Paid dispatch requires an operator-confirmed model route; no missing
model name defaults silently to Claude.

## Preserved experiment

- Accepted R1 product fingerprint, checked at preparation and before dispatch in
  both the Spider and BIRD source snapshots. The known Provider projection defect
  is not patched in these formal snapshots.
- Original Spider67 and BIRD-Interact300 manifests, supplied-input policy and scorer.
- Twenty model requests per attempt; the existing token limits, prompts, tool
  interfaces, project strategy and runtime watchdogs are unchanged.
- Four workers per active benchmark, one quota broker and a 20-dollar reserve.
- Distinct deterministic service ports per model/repeat, so an old live service is
  not accidentally reused. This does not make concurrent BIRD repeats safe against
  a shared PostgreSQL namespace; admit BIRD repeats sequentially unless database
  isolation has been separately verified.
- Spider trial trees receive the approved 8GiB memory limit before execution.
- Independent repeats never reuse previous-repeat answers. Same-run continuations
  retain valid wrong and valid correct outcomes alike.
- Newly prepared model campaigns default to a cumulative 300-dollar stop threshold
  across all three repeats and both benchmarks, per the user's November6 reply.
  This is not 300 dollars per task, repeat or benchmark. Existing explicit campaign
  limits remain unchanged unless separately amended. A recharge does not reset
  spending: use total_used deltas. The20-dollar balance reserve remains active.
- Non-Claude continuations retain the confirmed route and bind their child model
  explicitly; they must not fall back to the old Claude module default.

## Operator sequence

Do not run the paid command until the teacher confirms the corresponding gateway
group. Docker must be healthy before admitting BIRD. A Spider-only preparation is
supported while Docker remains unavailable.

Example preparation after the GPT group has been confirmed:

```powershell
python experiments/run_our_model_formal.py --output runs/latest_our_gpt_formal/replicate-01 --model gpt-5.6-terra --replicate 1 --benchmarks spider bird --prepare-only
```

Then explicitly admit the prepared run:

```powershell
python experiments/run_our_model_formal.py --output runs/latest_our_gpt_formal/replicate-01 --confirmed-model gpt-5.6-terra
```

For DeepSeek use `deepseek-v4-flash` and a different campaign directory. Prepare
each subsequent independent repeat just before admission, with `--replicate 2`
or `--replicate 3` and a fresh sibling output directory. Review the first actual
request/response model identities before expanding paid work. A confirmed route
records the operator's statement, not proof of the provider's hidden routing.

Do not restart a previously admitted output directory. Use audited same-run recovery,
preserving every attempt and the cumulative budget. Do not reuse unused crash
preparations from the earlier Claude campaign.

## Verification scope

Offline tests cover all three explicit model bindings, route mismatch rejection
before network setup, unchanged Spider worker options, memory-guard inheritance,
fresh model metadata and source-freeze checks, and model-aware continuation workers.
These tests do not prove remote model access or full online execution. Those checks
must happen after the user confirms a group switch. Current Claude BIRD resumptions
continue to use their original frozen service copies, not the updated fresh-run
service template.
